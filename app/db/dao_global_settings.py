# app/db/dao_global_settings.py
from __future__ import annotations
from app.remote.boundary import endpoint as office_endpoint

import psycopg
from typing import Optional, List

from app.db.dao_conn import get_conn, Row

@office_endpoint('app.db.dao_global_settings.get_roles')
def get_roles() -> List[Row]:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, nazwa,
                   COALESCE(can_view_invoices, 0) AS can_view_invoices,
                   COALESCE(can_edit_companies, 0) AS can_edit_companies,
                   COALESCE(can_manage_users, 0) AS can_manage_users,
                   COALESCE(can_view_finances, 0) AS can_view_finances,
                   COALESCE(can_export_data, 0) AS can_export_data,
                   COALESCE(can_access_admin_settings, 0) AS can_access_admin_settings
            FROM role
            ORDER BY id
            """
        )
        return cur.fetchall()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.get_role_tabs')
def get_role_tabs(rid: int) -> List[str]:
    from app.security.authorization import parse_tabs

    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT zakladki, COALESCE(can_access_admin_settings, 0) AS adm FROM role WHERE id = %s",
            (rid,),
        )
        row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        return []
    return parse_tabs(row["zakladki"], bool(row["adm"]))


@office_endpoint('app.db.dao_global_settings.set_role_tabs')
def set_role_tabs(rid: int, tabs: List[str]) -> None:
    conn = get_conn()
    try:
        cur = conn.cursor()
        from app.security.authorization import parse_tabs
        tabs = parse_tabs('|'.join(tabs))
        cur.execute("UPDATE role SET zakladki = %s,can_view_invoices=%s WHERE id = %s",
                    ("|".join(tabs), int('Faktury' in tabs), rid))
        conn.commit()
        from app.utils.request_cache import invalidate_permissions
        invalidate_permissions()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.get_role')
def get_role(rid: int) -> Optional[Row]:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, nazwa,
                   COALESCE(can_view_invoices, 0) AS can_view_invoices,
                   COALESCE(can_edit_companies, 0) AS can_edit_companies,
                   COALESCE(can_manage_users, 0) AS can_manage_users,
                   COALESCE(can_view_finances, 0) AS can_view_finances,
                   COALESCE(can_export_data, 0) AS can_export_data,
                   COALESCE(can_access_admin_settings, 0) AS can_access_admin_settings
            FROM role
            WHERE id = %s
            """,
            (rid,),
        )
        return cur.fetchone()
    finally:
        conn.close()


def _invoice_tabs(raw, admin_settings, enabled):
    from app.security.authorization import parse_tabs, TABS
    tabs = set(parse_tabs(raw, bool(admin_settings)))
    if enabled:
        tabs.add('Faktury')
    else:
        tabs.discard('Faktury')
    return '|'.join(tab for tab in TABS if tab in tabs)


@office_endpoint('app.db.dao_global_settings.add_role')
def add_role(
    nazwa: str,
    can_view_invoices: bool = False,
    can_edit_companies: bool = False,
    can_manage_users: bool = False,
    can_view_finances: bool = False,
    can_export_data: bool = False,
    can_access_admin_settings: bool = False,
) -> int:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO role (nazwa, can_view_invoices, can_edit_companies, can_manage_users,
                              can_view_finances, can_export_data, can_access_admin_settings, zakladki)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
            """,
            (
                nazwa,
                int(can_view_invoices),
                int(can_edit_companies),
                int(can_manage_users),
                int(can_view_finances),
                int(can_export_data),
                int(can_access_admin_settings),
                _invoice_tabs(None, can_access_admin_settings, can_view_invoices),
            ),
        )
        _new_id = cur.fetchone()[0]
        rid = _new_id
        conn.commit()
        from app.utils.request_cache import invalidate_permissions
        invalidate_permissions()
        return rid
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.update_role')
def update_role(rid: int, nazwa: str, **perms) -> None:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE role
            SET nazwa = %s,
                can_view_invoices = COALESCE(%s, can_view_invoices),
                can_edit_companies = COALESCE(%s, can_edit_companies),
                can_manage_users = COALESCE(%s, can_manage_users),
                can_view_finances = COALESCE(%s, can_view_finances),
                can_export_data = COALESCE(%s, can_export_data),
                can_access_admin_settings = COALESCE(%s, can_access_admin_settings)
            WHERE id = %s
            """,
            (
                nazwa,
                int(bool(perms["can_view_invoices"])) if "can_view_invoices" in perms else None,
                int(bool(perms["can_edit_companies"])) if "can_edit_companies" in perms else None,
                int(bool(perms["can_manage_users"])) if "can_manage_users" in perms else None,
                int(bool(perms["can_view_finances"])) if "can_view_finances" in perms else None,
                int(bool(perms["can_export_data"])) if "can_export_data" in perms else None,
                int(bool(perms["can_access_admin_settings"])) if "can_access_admin_settings" in perms else None,
                rid,
            ),
        )
        if 'can_view_invoices' in perms:
            row = cur.execute('SELECT zakladki,can_access_admin_settings FROM role WHERE id=%s FOR UPDATE', (rid,)).fetchone()
            if row:
                tabs = _invoice_tabs(row['zakladki'], row['can_access_admin_settings'], bool(perms['can_view_invoices']))
                cur.execute('UPDATE role SET zakladki=%s WHERE id=%s', (tabs, rid))
        conn.commit()
        from app.utils.request_cache import invalidate_permissions
        invalidate_permissions()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.delete_role')
def delete_role(rola_id: int) -> None:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM role WHERE id = %s", (rola_id,))
        conn.commit()
        from app.utils.request_cache import invalidate_permissions
        invalidate_permissions()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.get_user_permissions')
def get_user_permissions(pracownik_id: int) -> Row:
    from app.security.authorization import is_administrator
    if is_administrator(pracownik_id):
        conn = get_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT 1 AS can_view_invoices,
                       1 AS can_access_admin_settings,
                       1 AS can_manage_users
                """
            )
            return cur.fetchone()
        finally:
            conn.close()
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                MAX(COALESCE(r.can_view_invoices, 0)) AS can_view_invoices,
                MAX(COALESCE(r.can_access_admin_settings, 0)) AS can_access_admin_settings,
                MAX(COALESCE(r.can_manage_users, 0)) AS can_manage_users
            FROM pracownicy p
            JOIN role r ON p.rola_id = r.id
            WHERE p.id = %s
            """,
            (pracownik_id,),
        )
        return cur.fetchone()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.assign_role')
def assign_role(uid: int, rid: int, firma_id: int = 1) -> None:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "UPDATE pracownicy SET rola_id = %s, is_admin = %s WHERE id = %s",
            (rid, 1 if rid == 4 else 0, uid),
        )
        conn.commit()
        from app.utils.request_cache import invalidate_permissions
        invalidate_permissions()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.get_user_role')
def get_user_role(uid: int) -> Optional[int]:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT rola_id FROM pracownicy WHERE id = %s",
            (uid,),
        )
        row = cur.fetchone()
        return row["rola_id"] if row else None
    finally:
        conn.close()


# -------------------------
# Konta email i przypisania
# -------------------------
@office_endpoint('app.db.dao_global_settings.get_email_accounts')
def get_email_accounts() -> List[Row]:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                id,
                pracownik_id,
                email,
                serwer_imap, port_imap, ssl_imap,
                serwer_smtp, port_smtp, ssl_smtp,
                haslo_enc, aktywne
            FROM konta_email
            WHERE COALESCE(systemowe, 0) = 0
            ORDER BY id
            """
        )
        return cur.fetchall()
    finally:
        conn.close()

@office_endpoint('app.db.dao_global_settings.get_email_account')
def get_email_account(acc_id: int) -> Optional[Row]:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM konta_email WHERE id = %s", (acc_id,))
        return cur.fetchone()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.add_email_account')
def add_email_account(
    email: str,
    imap_server: str,
    smtp_server: str,
    haslo_enc: str,
    imap_port: int = 993,
    smtp_port: int = 465,
    ssl_imap: str = "SSL/TLS",
    ssl_smtp: str = "SSL/TLS",
    pracownik_id: Optional[int] = None,
) -> int:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO konta_email (
                pracownik_id, email,
                serwer_imap, port_imap, ssl_imap,
                serwer_smtp, port_smtp, ssl_smtp,
                haslo_enc, aktywne
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 1) RETURNING id
            """,
            (
                pracownik_id,
                email,
                imap_server,
                int(imap_port),
                ssl_imap,
                smtp_server,
                int(smtp_port),
                ssl_smtp,
                haslo_enc,
            ),
        )
        _new_id = cur.fetchone()[0]
        new_id = _new_id
        conn.commit()
        return new_id
    finally:
        conn.close()


def _retire_account_cache(conn, acc_id):
    # Lock account before folders, matching generation-fenced sync writes.
    conn.execute("SELECT id FROM foldery_email WHERE konto_id=%s ORDER BY id FOR UPDATE", (acc_id,)).fetchall()
    conn.execute("UPDATE wiadomosci_email SET uid='retired:' || id::text || ':' || uid, usunieta=1 "
                 "WHERE konto_id=%s AND uid NOT LIKE 'retired:%%'", (acc_id,))
    conn.execute("UPDATE foldery_email SET uidvalidity=NULL WHERE konto_id=%s", (acc_id,))
    conn.execute("DELETE FROM app_settings WHERE klucz=ANY(%s)",
                 ([f"email_status_snapshot_{acc_id}", f"email_full_sweep_{acc_id}",
                   f"email_initial_sync_complete_{acc_id}"],))


@office_endpoint('app.db.dao_global_settings.update_email_account')
def update_email_account(
    acc_id: int,
    email: str,
    imap_server: str,
    smtp_server: str,
    haslo_enc: str,
) -> None:
    conn = get_conn()
    try:
        before = conn.execute("SELECT * FROM konta_email WHERE id=%s FOR UPDATE", (acc_id,)).fetchone()
        if before is None:
            return
        conn.execute("""UPDATE konta_email SET email=%s,serwer_imap=%s,serwer_smtp=%s,haslo_enc=%s,
            connection_revision=connection_revision+1 WHERE id=%s""",
            (email, imap_server, smtp_server, haslo_enc, acc_id))
        if (before["email"], before["serwer_imap"]) != (email, imap_server):
            _retire_account_cache(conn, acc_id)
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.update_email_account_connection')
def update_email_account_connection(
    acc_id: int,
    email: str,
    imap: str,
    imap_port: int,
    smtp: str,
    smtp_port: int,
    ssl_imap: str,
    ssl_smtp: str,
    *, haslo_enc: Optional[str] = None,
) -> None:
    conn = get_conn()
    try:
        before = conn.execute("SELECT * FROM konta_email WHERE id=%s FOR UPDATE", (acc_id,)).fetchone()
        if before is None:
            return
        if before["haslo_enc"] and (haslo_enc is None or haslo_enc == before["haslo_enc"]):
            from app.email.email_connection import check_saved_login
            check_saved_login(before, email, imap, imap_port, ssl_imap, smtp, smtp_port, ssl_smtp)
        identity_changed = (before["email"], before["serwer_imap"], before["port_imap"], before["ssl_imap"]) != (email, imap, imap_port, ssl_imap)
        conn.execute("""UPDATE konta_email SET email=%s, serwer_imap=%s, port_imap=%s,
            serwer_smtp=%s, port_smtp=%s, ssl_imap=%s, ssl_smtp=%s,
            haslo_enc=COALESCE(%s,haslo_enc), connection_revision=connection_revision+1 WHERE id=%s""",
            (email, imap, imap_port, smtp, smtp_port, ssl_imap, ssl_smtp, haslo_enc, acc_id))
        if identity_changed:
            _retire_account_cache(conn, acc_id)
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.update_email_account_password')
def update_email_account_password(acc_id: int, haslo_enc: str) -> None:
    conn = get_conn()
    try:
        conn.execute(
            "UPDATE konta_email SET haslo_enc=%s, connection_revision=connection_revision+1 WHERE id=%s", (haslo_enc, acc_id)
        )
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.get_account_employee_ids')
def get_account_employee_ids(konto_id: int) -> List[int]:
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT pracownik_id FROM pracownik_konto_email WHERE konto_id = %s",
            (konto_id,),
        ).fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.set_account_employees')
def set_account_employees(konto_id: int, employee_ids: List[int]) -> None:
    conn = get_conn()
    try:
        conn.execute(
            "DELETE FROM pracownik_konto_email WHERE konto_id = %s", (konto_id,)
        )
        conn.cursor().executemany(
            "INSERT INTO pracownik_konto_email (konto_id, pracownik_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            [(konto_id, int(e)) for e in employee_ids],
        )
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.toggle_email_account_active')
def toggle_email_account_active(acc_id: int) -> None:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT aktywne FROM konta_email WHERE id=%s", (acc_id,))
        row = cur.fetchone()
        if not row:
            return
        new_val = 0 if row["aktywne"] else 1
        cur.execute("UPDATE konta_email SET aktywne=%s WHERE id=%s", (new_val, acc_id))
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.delete_email_account')
def delete_email_account(konto_id: int) -> None:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM konta_email WHERE id = %s", (konto_id,))
        cur.execute("DELETE FROM pracownik_konto_email WHERE konto_id = %s", (konto_id,))
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.get_email_assignments')
def get_email_assignments() -> List[Row]:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT pke.konto_id, ke.email, pke.pracownik_id, pr.email AS pracownik_email
            FROM pracownik_konto_email pke
            JOIN konta_email ke ON ke.id = pke.konto_id
            JOIN pracownicy pr ON pr.id = pke.pracownik_id
            ORDER BY ke.email, pr.email
            """
        )
        return cur.fetchall()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.assign_email_to_employee')
def assign_email_to_employee(konto_id: int, pracownik_id: int) -> None:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO pracownik_konto_email (konto_id, pracownik_id)
            VALUES (%s, %s)
            ON CONFLICT DO NOTHING
            """,
            (konto_id, pracownik_id),
        )
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.remove_email_assignment')
def remove_email_assignment(konto_id: int, pracownik_id: int) -> None:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            DELETE FROM pracownik_konto_email
            WHERE konto_id = %s AND pracownik_id = %s
            """,
            (konto_id, pracownik_id),
        )
        conn.commit()
    finally:
        conn.close()


# -------------------------
# Cenniki i usługi
# -------------------------
@office_endpoint('app.db.dao_global_settings.get_global_pricing')
def get_global_pricing() -> List[Row]:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, klucz, cena_netto_ksiegowosc, cena_za_dokument_ponad_limit,
                   zdrowotna, netto, brutto, updated_at
            FROM cenniki
            ORDER BY klucz
            """
        )
        return cur.fetchall()
    finally:
        conn.close()

@office_endpoint('app.db.dao_global_settings.get_pricing_kadry')
def get_pricing_kadry() -> List[Row]:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, klucz, cena_netto_kadry, cena_brutto_kadry, opis, updated_at
            FROM cenniki_kadry
            ORDER BY klucz
            """
        )
        return cur.fetchall()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.get_extra_services')
def get_extra_services() -> List[Row]:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, nazwa, cena_netto, stawka_vat, COALESCE(kategoria, '') AS kategoria
            FROM uslugi_dodatkowe
            ORDER BY nazwa
            """
        )
        return cur.fetchall()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.update_global_pricing_item')
def update_global_pricing_item(
    klucz: str,
    cena_netto_ksiegowosc: float,
    cena_za_dokument_ponad_limit: float,
    zdrowotna: float,
    netto: float,
    brutto: float,
) -> None:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE cenniki
            SET cena_netto_ksiegowosc = %s,
                cena_za_dokument_ponad_limit = %s,
                zdrowotna = %s,
                netto = %s,
                brutto = %s,
                updated_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS')
            WHERE klucz = %s
            """,
            (cena_netto_ksiegowosc, cena_za_dokument_ponad_limit, zdrowotna, netto, brutto, klucz),
        )
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.add_global_pricing_item')
def add_global_pricing_item(
    klucz: str,
    cena_netto_ksiegowosc: float,
    cena_za_dokument_ponad_limit: float,
    zdrowotna: float,
    netto: float,
    brutto: float,
) -> None:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO cenniki (klucz, cena_netto_ksiegowosc, cena_za_dokument_ponad_limit,
                                 zdrowotna, netto, brutto)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (klucz, cena_netto_ksiegowosc, cena_za_dokument_ponad_limit, zdrowotna, netto, brutto),
        )
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.add_pricing_kadry_item')
def add_pricing_kadry_item(
    klucz: str,
    cena_netto_kadry: float,
    cena_brutto_kadry: float,
    opis: str,
) -> None:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO cenniki_kadry (klucz, cena_netto_kadry, cena_brutto_kadry, cena, opis)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (klucz, cena_netto_kadry, cena_brutto_kadry, cena_netto_kadry, opis),
        )
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.update_pricing_kadry_item')
def update_pricing_kadry_item(
    klucz: str,
    cena_netto_kadry: float,
    cena_brutto_kadry: float,
    opis: str,
) -> None:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE cenniki_kadry
            SET cena_netto_kadry = %s,
                cena_brutto_kadry = %s,
                opis = %s,
                updated_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS')
            WHERE klucz = %s
            """,
            (cena_netto_kadry, cena_brutto_kadry, opis, klucz),
        )
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.add_extra_service')
def add_extra_service(nazwa: str, cena_netto: float, stawka_vat: str, kategoria: str) -> None:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO uslugi_dodatkowe (nazwa, cena_netto, stawka_vat, kategoria)
            VALUES (%s, %s, %s, %s)
            """,
            (nazwa, cena_netto, stawka_vat, kategoria),
        )
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.delete_extra_service')
def delete_extra_service(usluga_id: int) -> None:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM uslugi_dodatkowe WHERE id = %s", (usluga_id,))
        conn.commit()
    finally:
        conn.close()


@office_endpoint('app.db.dao_global_settings.update_extra_service_by_name')
def update_extra_service_by_name(
    old_name: str,
    nazwa: str,
    cena_netto: float,
    stawka_vat: str,
    kategoria: str,
) -> None:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE uslugi_dodatkowe
            SET nazwa = %s, cena_netto = %s, stawka_vat = %s, kategoria = %s
            WHERE nazwa = %s
            """,
            (nazwa, cena_netto, stawka_vat, kategoria, old_name),
        )
        conn.commit()
    finally:
        conn.close()
