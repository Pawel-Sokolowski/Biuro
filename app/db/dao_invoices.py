from app.remote.boundary import endpoint as office_endpoint
import psycopg
import json
from decimal import Decimal
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List, Tuple

from app.db.company_labels import company_label_sql
from app.db.dao_conn import get_conn, Row
from app.utils.money import decimal_amount
from app.utils.payment_terms import default_due_date
from app.invoices.positions import decode_positions, normalize_position, reverse_positions, totals
from app.security.authorization import is_administrator, can_manage_invoices

DATE_FMT = "%Y-%m-%d"
DATETIME_FMT = "%Y-%m-%d %H:%M:%S"


class InvoiceLockedError(ValueError):
    """Próba zmiany faktury, która została już wystawiona (wyeksportowana)."""


class InvoiceConflictError(ValueError):
    """The caller edited a revision that has since been replaced."""


def _now_date() -> str:
    return datetime.now().strftime(DATE_FMT)


def _now_datetime() -> str:
    return datetime.now().strftime(DATETIME_FMT)


def _safe_commit(conn: psycopg.Connection):
    try:
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _row_to_dict(row: Optional[Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    result = dict(row)
    # Keep the public/UI DTO compatible; stored amounts and calculations are exact.
    for field in ('kwota_netto', 'kwota_brutto'):
        if result.get(field) is not None:
            result[field] = float(result[field])
    return result


@office_endpoint('app.db.dao_invoices.get_invoice_by_id')
def get_invoice_by_id(invoice_id: int) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT * FROM faktury WHERE id = %s", (invoice_id,))
        row = cur.fetchone()
        return _row_to_dict(row)
    finally:
        conn.close()


@office_endpoint('app.db.dao_invoices.get_invoice_selection')
def get_invoice_selection(invoice_ids: List[int], actor_id: int, *, details: bool = False) -> List[Dict[str, Any]]:
    """Read selected invoices in caller order, omitting missing invoices."""
    if not invoice_ids or not can_manage_invoices(actor_id):
        return []
    fields = "*" if details else "id, numer, ksef_numer"
    with get_conn() as conn:
        rows = conn.execute(f"SELECT {fields} FROM faktury WHERE id = ANY(%s)", (invoice_ids,)).fetchall()
    by_id = {row["id"]: _row_to_dict(row) for row in rows}
    return [by_id[invoice_id] for invoice_id in invoice_ids if invoice_id in by_id]


@office_endpoint('app.db.dao_invoices.get_invoice_for_company_month')
def get_invoice_for_company_month(firma_id: int, miesiac: str) -> Optional[Dict[str, Any]]:
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT * FROM faktury WHERE firma_id = %s AND miesiac = %s AND rodzaj = 'faktura' "
            "AND COALESCE(reczna, 0) = 0 AND cancelled_at IS NULL",
            (firma_id, miesiac),
        )
        row = cur.fetchone()
        return _row_to_dict(row)
    finally:
        conn.close()


@office_endpoint('app.db.dao_invoices.list_invoices_for_company')
def list_invoices_for_company(firma_id: int) -> List[Dict[str, Any]]:
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT * FROM faktury WHERE firma_id = %s ORDER BY miesiac DESC, created_at DESC",
            (firma_id,),
        )
        rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


@office_endpoint('app.db.dao_invoices.get_exported_invoices')
def get_exported_invoices(pracownik_id: Optional[int] = None) -> List[Dict[str, Any]]:
    if pracownik_id is not None and not can_manage_invoices(pracownik_id):
        return []
    conn = get_conn()
    cur = conn.cursor()
    try:
        sql = """
            SELECT f.*, COALESCE(NULLIF(f.nabywca_pelna, ''), c.nazwa, k.nazwa) AS firma_nazwa
            FROM faktury f
            LEFT JOIN firmy c ON f.firma_id = c.id
            LEFT JOIN kontrahenci k ON f.kontrahent_id = k.id
            WHERE COALESCE(f.eksportowana, 0) = 1 AND f.rodzaj <> 'proforma'
        """
        params: List[Any] = []
        cur.execute(sql + " ORDER BY f.updated_at DESC, f.created_at DESC", params)
        rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


def _sync_extra_service_allocations(conn, invoice_id: int, positions: List[dict]) -> None:
    """Rezerwuje wpis ewidencji na jednej fakturze; usunięcie szkicu zwalnia wpis."""
    invoice = conn.execute("SELECT firma_id, miesiac, rodzaj FROM faktury WHERE id = %s", (invoice_id,)).fetchone()
    if not invoice or invoice["rodzaj"] != "faktura":
        return
    row_ids = [int(p["extra_service_row_id"]) for p in positions if p.get("extra_service_row_id")]
    if len(row_ids) != len(set(row_ids)):
        raise ValueError("Ta sama czynność dodatkowa występuje na fakturze więcej niż raz.")
    conn.execute("DELETE FROM faktury_uslugi_dodatkowe WHERE invoice_id = %s", (invoice_id,))
    for row_id in row_ids:
        service = conn.execute(
            "SELECT firma_id, miesiac FROM uslugi_dodatkowe_firma WHERE id = %s", (row_id,)
        ).fetchone()
        if not service or (service["firma_id"], service["miesiac"]) != (invoice["firma_id"], invoice["miesiac"]):
            raise ValueError("Czynność dodatkowa nie należy do firmy i miesiąca faktury.")
        other = conn.execute(
            "SELECT invoice_id FROM faktury_uslugi_dodatkowe WHERE extra_service_row_id = %s", (row_id,)
        ).fetchone()
        if other:
            raise ValueError("Czynność dodatkowa znajduje się już na innej fakturze.")
        conn.execute(
            "INSERT INTO faktury_uslugi_dodatkowe (extra_service_row_id, invoice_id) VALUES (%s, %s)",
            (row_id, invoice_id),
        )


def _refresh_annual_activity_draft(conn, invoice_id: int, activity_id: int, quantity: int) -> bool:
    draft = conn.execute(
        """SELECT pozycje_json FROM faktury
           WHERE id = %s AND COALESCE(eksportowana, 0) = 0 AND status = 'robocza' AND cancelled_at IS NULL
           FOR UPDATE""", (invoice_id,),
    ).fetchone()
    if not draft:
        return False
    positions = decode_positions(draft['pozycje_json'])
    if not positions or any(not isinstance(item, dict) for item in positions):
        return False
    matches = [index for index, item in enumerate(positions) if item.get('extra_service_row_id') == activity_id]
    if len(matches) != 1 or (not quantity and len(positions) == 1):
        return False
    index = matches[0]
    if quantity:
        positions[index] = normalize_position({**positions[index], 'ilosc': quantity})
    else:
        del positions[index]
        conn.execute('DELETE FROM faktury_uslugi_dodatkowe WHERE invoice_id = %s AND extra_service_row_id = %s',
                     (invoice_id, activity_id))
    netto, brutto = totals(positions)
    conn.execute(
        """UPDATE faktury SET pozycje_json = %s, kwota_netto = %s, kwota_brutto = %s,
           updated_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS') WHERE id = %s""",
        (json.dumps(positions, ensure_ascii=False), netto, brutto, invoice_id),
    )
    return True


def _backfill_extra_service_allocations(conn, firma_id: int, miesiac: str) -> None:
    """Rozpoznaje już zafakturowane wpisy również dla faktur sprzed migracji."""
    ledger = [dict(row) for row in conn.execute(
        "SELECT * FROM uslugi_dodatkowe_firma WHERE firma_id = %s AND miesiac = %s ORDER BY id",
        (firma_id, miesiac),
    ).fetchall()]
    allocations = {row["extra_service_row_id"]: row["invoice_id"] for row in conn.execute(
        "SELECT a.extra_service_row_id, COALESCE(a.invoice_id, -a.trash_id) AS invoice_id "
        "FROM faktury_uslugi_dodatkowe a JOIN uslugi_dodatkowe_firma uf ON uf.id = a.extra_service_row_id "
        "LEFT JOIN faktury f ON f.id = a.invoice_id "
        "WHERE uf.firma_id = %s AND uf.miesiac = %s AND f.cancelled_at IS NULL",
        (firma_id, miesiac),
    ).fetchall()}
    ledger_by_id = {row["id"]: row for row in ledger}
    for invoice in conn.execute(
        "SELECT id, pozycje_json FROM faktury WHERE firma_id = %s AND miesiac = %s "
        "AND rodzaj = 'faktura' AND cancelled_at IS NULL ORDER BY id", (firma_id, miesiac),
    ).fetchall():
        try:
            positions = json.loads(invoice["pozycje_json"] or "[]")
        except (ValueError, TypeError):
            continue
        if not isinstance(positions, list):
            continue
        used = set()
        for position in positions:
            if not isinstance(position, dict) or not position.get("usluga_id"):
                continue
            row_id = position.get("extra_service_row_id")
            if row_id in ledger_by_id:
                matches = [ledger_by_id[row_id]]
            else:
                try:
                    quantity = float(position.get("ilosc") or 0)
                    price = position.get("cena_netto")
                    if price in (None, ""):
                        price = float(position.get("netto") or position.get("wartosc_netto") or 0) / quantity
                    matches = [row for row in ledger if row["usluga_id"] == int(position["usluga_id"])
                               and round(float(row["ilosc"]), 2) == round(quantity, 2)
                               and round(float(row["cena_netto"]), 2) == round(float(price), 2)]
                except (ValueError, TypeError, ZeroDivisionError):
                    continue
                matches.sort(key=lambda row: (allocations.get(row["id"]) != invoice["id"], row["id"]))
            for row in matches:
                service_id = row["id"]
                if service_id in used or allocations.get(service_id) not in (None, invoice["id"]):
                    continue
                used.add(service_id)
                if service_id not in allocations:
                    conn.execute(
                        "INSERT INTO faktury_uslugi_dodatkowe (extra_service_row_id, invoice_id) VALUES (%s, %s)",
                        (service_id, invoice["id"]),
                    )
                    allocations[service_id] = invoice["id"]
                break


@office_endpoint('app.db.dao_invoices.generate_extra_services_invoice')
def generate_extra_services_invoice(firma_id: int, miesiac: str, actor_id: Optional[int] = None) -> dict:
    """Dopisuje wyłącznie nowe wykonane czynności do osobnego szkicu faktury.

    Wystawione faktury i ich pozycje pozostają bez zmian. Rezerwacje wpisów
    ewidencji chronią przed podwójnym naliczeniem po ponownym generowaniu.
    """
    datetime.strptime(miesiac, "%Y-%m")
    if actor_id is not None and not can_access_invoice(actor_id, firma_id):
        raise PermissionError("Brak dostępu do faktur tej firmy.")
    conn = get_conn()
    try:
        conn.execute("SELECT pg_advisory_xact_lock(748202)")
        company = conn.execute("SELECT id FROM firmy WHERE id = %s FOR UPDATE", (firma_id,)).fetchone()
        if not company:
            raise ValueError("Nie znaleziono firmy.")
        _backfill_extra_service_allocations(conn, firma_id, miesiac)
        draft = conn.execute(
            "SELECT * FROM faktury WHERE firma_id = %s AND miesiac = %s AND rodzaj = 'faktura' "
            "AND dodatkowa = 1 AND COALESCE(eksportowana, 0) = 0 ORDER BY id LIMIT 1 FOR UPDATE",
            (firma_id, miesiac),
        ).fetchone()
        rows = conn.execute("""
            SELECT uf.*, u.nazwa, u.kategoria, u.stawka_vat
            FROM uslugi_dodatkowe_firma uf
            JOIN uslugi_dodatkowe u ON u.id = uf.usluga_id
            LEFT JOIN zadania z ON z.id = uf.zadanie_id
            LEFT JOIN faktury_uslugi_dodatkowe a ON a.extra_service_row_id = uf.id
            WHERE uf.firma_id = %s AND uf.miesiac = %s AND uf.fakturowac = 1
              AND uf.ilosc > 0 AND (uf.zadanie_id IS NULL OR z.status = 'Zakończone')
              AND a.extra_service_row_id IS NULL
            ORDER BY uf.id FOR UPDATE OF uf
        """, (firma_id, miesiac)).fetchall()
        if not rows:
            conn.commit()  # utrwalamy także rezerwacje faktur historycznych
            return {"id": draft["id"] if draft else None, "created": False, "skipped": not bool(draft),
                    "unchanged": bool(draft), "dodatkowa": True, "firma_id": firma_id, "miesiac": miesiac}
        positions = json.loads(draft["pozycje_json"]) if draft else []
        for row in rows:
            item = normalize_position({
                "nazwa": row["nazwa"], "ilosc": row["ilosc"], "cena_netto": row["cena_netto"],
                "vat": row["stawka_vat"], "jednostka": row["jednostka"] or "szt.",
                "kategoria": row["kategoria"], "usluga_id": row["usluga_id"],
                "extra_service_row_id": row["id"], "generated": True,
            })
            positions.append(item)
        netto, brutto = totals(positions)
        if draft:
            invoice_id = draft["id"]
            conn.execute(
                "UPDATE faktury SET pozycje_json = %s, kwota_netto = %s, kwota_brutto = %s, "
                "updated_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS') WHERE id = %s",
                (json.dumps(positions, ensure_ascii=False), netto, brutto, invoice_id),
            )
        else:
            today = _now_date()
            due = default_due_date(datetime.strptime(today, DATE_FMT).date()).strftime(DATE_FMT)
            invoice_id = conn.execute(
                "INSERT INTO faktury (firma_id, miesiac, reczna, dodatkowa, kwota_netto, kwota_brutto, "
                "data_wystawienia, data_sprzedazy, termin_platnosci, pozycje_json, status, rodzaj) "
                "VALUES (%s, %s, 1, 1, %s, %s, %s, %s, %s, %s, 'robocza', 'faktura') RETURNING id",
                (firma_id, miesiac, netto, brutto, today, today, due, json.dumps(positions, ensure_ascii=False)),
            ).fetchone()[0]
        _sync_extra_service_allocations(conn, invoice_id, positions)
        conn.commit()
        return {"id": invoice_id, "created": not bool(draft), "skipped": False, "dodatkowa": True,
                "firma_id": firma_id, "miesiac": miesiac, "pozycje": positions,
                "kwota_netto": netto, "kwota_brutto": brutto}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _get_or_create_draft_invoice_for_company(
    firma_id: int, miesiac: str, pracownik_id: Optional[int] = None, *, connection=None
) -> int:
    owns_connection = connection is None
    conn = get_conn() if owns_connection else connection
    cur = conn.cursor()
    try:
        # Serialize the no-draft-yet case as well as reads of existing drafts.
        # NO KEY UPDATE remains compatible with service-ledger FK checks.
        cur.execute("SELECT id FROM firmy WHERE id = %s FOR NO KEY UPDATE", (firma_id,))
        cur.execute(
            """
            SELECT id
            FROM faktury
            WHERE firma_id = %s
              AND miesiac = %s
              AND COALESCE(eksportowana, 0) = 0
              AND rodzaj = 'faktura'
              AND COALESCE(reczna, 0) = 0
            ORDER BY CASE WHEN COALESCE(status, '') = 'robocza' THEN 0 ELSE 1 END,
                     updated_at DESC,
                     id DESC
            LIMIT 1
            FOR UPDATE
            """,
            (firma_id, miesiac),
        )
        row = cur.fetchone()
        if row:
            return dict(row)["id"]

        today = _now_date()
        termin = default_due_date(datetime.strptime(today, DATE_FMT).date()).strftime(DATE_FMT)
        cur.execute(
            """
            INSERT INTO faktury (
                firma_id, miesiac, kwota_netto, kwota_brutto,
                data_wystawienia, data_sprzedazy, termin_platnosci,
                pozycje_json, eksportowana, status, created_at, updated_at
            ) VALUES (%s, %s, 0, 0, %s, %s, %s, %s, 0, 'robocza', to_char(now(), 'YYYY-MM-DD HH24:MI:SS'), to_char(now(), 'YYYY-MM-DD HH24:MI:SS')) RETURNING id
            """,
            (firma_id, miesiac, today, today, termin, "[]"),
        )
        _new_id = cur.fetchone()[0]
        invoice_id = _new_id
        if owns_connection:
            conn.commit()
        return invoice_id
    finally:
        if owns_connection:
            conn.close()


def _recalculate_invoice_totals(conn: psycopg.Connection, invoice_id: int):
    cur = conn.cursor()
    cur.execute(
        "SELECT ilosc, cena_netto, wartosc_netto FROM faktury_pozycje WHERE invoice_id = %s",
        (invoice_id,),
    )
    rows = cur.fetchall()
    total_netto = 0.0
    for r in rows:
        if isinstance(r, Row):
            wart_net = r["wartosc_netto"] if r["wartosc_netto"] is not None else 0.0
        else:
            wart_net = r[2] if len(r) > 2 and r[2] is not None else 0.0
        total_netto += float(wart_net)
    total_netto = round(total_netto, 2)
    total_brutto = round(total_netto * 1.23, 2)
    cur.execute(
        "UPDATE faktury SET kwota_netto = %s, kwota_brutto = %s, updated_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS') WHERE id = %s",
        (total_netto, total_brutto, invoice_id),
    )


@office_endpoint('app.db.dao_invoices.add_invoice_item_for_service')
def add_invoice_item_for_service(
    firma_id: int,
    usluga_id: int,
    ilosc_hours: float,
    miesiac: str,
    pracownik_id: Optional[int] = None,
    cena_netto: Optional[float] = None,
    jednostka: str = "godz.",
    zadanie_id: Optional[int] = None,
    *, connection=None,
) -> Optional[int]:
    if ilosc_hours is None or ilosc_hours <= 0:
        return None

    owns_connection = connection is None
    conn = get_conn() if owns_connection else connection
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT id, nazwa, cena_netto, stawka_vat FROM uslugi_dodatkowe WHERE id = %s",
            (usluga_id,),
        )
        svc_row = cur.fetchone()
        if not svc_row:
            return None
        svc = dict(svc_row)
        cena_netto = (
            float(cena_netto)
            if cena_netto is not None
            else float(svc.get("cena_netto") or 0.0)
        )
        nazwa = svc.get("nazwa") or "Usługa dodatkowa"
        stawka_vat = svc.get("stawka_vat") if svc.get("stawka_vat") is not None else "23"
        task = None
        if zadanie_id is not None:
            task = cur.execute("SELECT firma_id, status FROM zadania WHERE id = %s", (zadanie_id,)).fetchone()
            if not task or task["firma_id"] != firma_id:
                raise ValueError("Zadanie czynności dodatkowej musi należeć do tej firmy.")

        ilosc_rounded = round(float(ilosc_hours), 2)
        if ilosc_rounded <= 0:
            return None

        # Ewidencja usługi jest niezależna od faktury. Pozostaje także po jej
        # wycofaniu/usunięciu. Najpierw trwale zapisujemy ją w PostgreSQL.
        cur.execute(
            """
            INSERT INTO uslugi_dodatkowe_firma
                (firma_id, miesiac, usluga_id, ilosc, cena_netto, fakturowac, jednostka, zadanie_id)
            VALUES (%s, %s, %s, %s, %s, 1, %s, %s) RETURNING id
            """,
            (firma_id, miesiac, usluga_id, ilosc_rounded, cena_netto, jednostka, zadanie_id),
        )
        extra_service_row_id = cur.fetchone()[0]
        if owns_connection:
            conn.commit()
        if task and task["status"] != "Zakończone":
            return None

        # The company lock serializes draft creation with regeneration; invoice
        # row locks serialize the merge with editing and issuance. Do not take
        # the numbering advisory lock after these rows (issuance takes it first).
        cur.execute("SELECT id FROM firmy WHERE id = %s FOR NO KEY UPDATE", (firma_id,))

        # Gdy faktura została już wystawiona, nie tworzymy drugiej faktury
        # za ten sam miesiąc: usługa poczeka w ewidencji na jej regenerację.
        cur.execute(
            """
            SELECT COALESCE(eksportowana, 0)
            FROM faktury
            WHERE firma_id = %s AND miesiac = %s
              AND rodzaj = 'faktura' AND COALESCE(reczna, 0) = 0
            ORDER BY id FOR UPDATE
            """,
            (firma_id, miesiac),
        )
        existing = cur.fetchall()
        if any(row[0] for row in existing):
            return None

        invoice_id = _get_or_create_draft_invoice_for_company(firma_id, miesiac, pracownik_id, connection=conn)

        cur.execute("SELECT pozycje_json, eksportowana FROM faktury WHERE id = %s FOR UPDATE", (invoice_id,))
        invoice_row = cur.fetchone()
        if not invoice_row or invoice_row["eksportowana"]:
            return None
        try:
            positions = json.loads(invoice_row["pozycje_json"] or "[]") if invoice_row else []
        except (TypeError, json.JSONDecodeError):
            positions = []

        position = normalize_position({
            "nazwa": nazwa, "ilosc": ilosc_rounded, "jednostka": jednostka,
            "cena_netto": round(cena_netto, 2), "vat": stawka_vat,
            "kategoria": svc.get("kategoria") or "usługi dodatkowe", "usluga_id": usluga_id,
            "extra_service_row_id": extra_service_row_id, "generated": False,
        })
        positions.append(position)

        cur.execute(
            """
            INSERT INTO faktury_pozycje (
                invoice_id, usluga_id, nazwa, ilosc, cena_netto, wartosc_netto, stawka_vat, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                invoice_id,
                usluga_id,
                nazwa,
                decimal_amount(ilosc_rounded),
                decimal_amount(round(cena_netto, 2)),
                decimal_amount(position["netto"]),
                str(stawka_vat),
                _now_datetime(),
            ),
        )

        cur.execute(
            """
            UPDATE faktury
            SET kwota_netto = %s, kwota_brutto = %s,
                pozycje_json = %s, updated_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS')
            WHERE id = %s AND COALESCE(eksportowana, 0) = 0
            """,
            (
                round(sum(float(p.get("netto") or 0) for p in positions), 2),
                round(sum(float(p.get("brutto") or 0) for p in positions), 2),
                json.dumps(positions, ensure_ascii=False),
                invoice_id,
            ),
        )
        if cur.rowcount != 1:
            raise InvoiceLockedError("Faktura została już wystawiona. Usługa pozostaje w ewidencji.")

        _sync_extra_service_allocations(conn, invoice_id, positions)
        if owns_connection:
            conn.commit()
        return invoice_id

    except Exception:
        if owns_connection:
            conn.rollback()
        raise

    finally:
        if owns_connection:
            conn.close()


@office_endpoint('app.db.dao_invoices.add_custom_invoice_item')
def add_custom_invoice_item(
    invoice_id: int,
    opis: str,
    ilosc: float,
    cena_netto: float,
    stawka_vat: str = "23",
) -> bool:
    conn = get_conn()
    cur = conn.cursor()
    try:
        ilosc_r = round(float(ilosc), 2)
        cena_r = round(float(cena_netto), 2)
        wart_net = round(ilosc_r * cena_r, 2)
        cur.execute(
            """
            INSERT INTO faktury_pozycje (
                invoice_id, usluga_id, nazwa, ilosc, cena_netto, wartosc_netto, stawka_vat, created_at
            ) VALUES (%s, NULL, %s, %s, %s, %s, %s, %s) RETURNING id
            """,
            (invoice_id, opis, decimal_amount(ilosc_r), decimal_amount(cena_r),
             decimal_amount(wart_net), str(stawka_vat), _now_datetime()),
        )
        _new_id = cur.fetchone()[0]
        _recalculate_invoice_totals(conn, invoice_id)
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@office_endpoint('app.db.dao_invoices.create_manual_invoice')
def create_manual_invoice(
    buyer_type: str,
    buyer_id: int,
    positions: List[Dict[str, Any]],
    data_wystawienia: str,
    data_sprzedazy: str,
    termin_platnosci: str,
    podstawa_zwolnienia: str = "",
    rodzaj: str = "faktura",
    opis_dodatkowy: str = "",
    *, actor_id: Optional[int] = None,
) -> int:
    """Tworzy roboczą fakturę ręczną (zwykłą, zaliczkową lub proforma) dla firmy lub kontrahenta."""
    if actor_id is not None and not can_manage_invoices(actor_id):
        raise PermissionError('Brak dostępu do obsługi faktur.')
    if rodzaj not in ("faktura", "zaliczkowa", "proforma"):
        raise ValueError("Nieobsługiwany rodzaj dokumentu.")
    if buyer_type not in ("firma", "kontrahent"):
        raise ValueError("Wybierz nabywcę faktury.")
    if not positions:
        raise ValueError("Faktura musi zawierać co najmniej jedną pozycję.")
    normalized = [normalize_position(position) for position in positions]
    if any(not item.get("nazwa") for item in normalized):
        raise ValueError("Każda pozycja musi mieć nazwę.")
    netto, brutto = totals(normalized)
    conn = get_conn()
    try:
        if buyer_type == "firma":
            buyer = conn.execute("SELECT * FROM firmy WHERE id = %s", (buyer_id,)).fetchone()
            if not buyer:
                raise ValueError("Nie znaleziono firmy.")
            buyer = dict(buyer)
            firma_id, kontrahent_id = buyer_id, None
            buyer_data = {
                "nabywca_skrocona": buyer.get("nazwa_skrocona") or buyer["nazwa"],
                "nabywca_pelna": buyer["nazwa"],
                "nabywca_adres": " ".join(filter(None, [buyer.get("ulica"), buyer.get("adres_budynek"), buyer.get("adres_lokal")])),
                "nabywca_kod": buyer.get("kod_pocztowy"), "nabywca_miasto": buyer.get("miasto"),
                "nabywca_nip": buyer.get("nip"), "nabywca_regon": buyer.get("regon"),
                "nabywca_kraj": buyer.get("kraj") or "Polska", "nabywca_email": buyer.get("adres_email"),
            }
        else:
            buyer = conn.execute("SELECT * FROM kontrahenci WHERE id = %s", (buyer_id,)).fetchone()
            if not buyer:
                raise ValueError("Nie znaleziono kontrahenta.")
            buyer = dict(buyer)
            firma_id, kontrahent_id = None, buyer_id
            buyer_data = {
                "nabywca_skrocona": buyer["nazwa"], "nabywca_pelna": buyer["nazwa"],
                "nabywca_adres": buyer.get("adres"), "nabywca_kod": buyer.get("kod"),
                "nabywca_miasto": buyer.get("miasto"), "nabywca_nip": buyer.get("nip"),
                "nabywca_regon": buyer.get("regon"), "nabywca_kraj": buyer.get("kraj") or "Polska",
                "nabywca_email": buyer.get("email"),
            }
        miesiac = (data_wystawienia or _now_date())[:7]
        columns = ["firma_id", "kontrahent_id", "reczna", "miesiac", "kwota_netto", "kwota_brutto",
                   "data_wystawienia", "data_sprzedazy", "termin_platnosci", "pozycje_json", "status", "rodzaj"]
        columns.append("podstawa_zwolnienia")
        values = [firma_id, kontrahent_id, 1, miesiac, netto, brutto, data_wystawienia,
                  data_sprzedazy, termin_platnosci, json.dumps(normalized, ensure_ascii=False), "robocza", rodzaj]
        values.append(podstawa_zwolnienia.strip())
        if description := (opis_dodatkowy or "").strip():
            columns.append("opis_dodatkowy")
            values.append(description)
        columns.extend(buyer_data)
        values.extend(buyer_data.values())
        marks = ", ".join("%s" for _ in columns)
        cur = conn.execute(f"INSERT INTO faktury ({', '.join(columns)}) VALUES ({marks}) RETURNING id", values)
        conn.commit()
        return int(cur.fetchone()[0])
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


PAYMENT_TRIGGER_KINDS = ("zaliczkowa", "proforma")
_COPIED_COLUMNS = (
    "firma_id", "kontrahent_id", "kwota_netto", "kwota_brutto", "pozycje_json", "podstawa_zwolnienia",
    "opis_dodatkowy",
    "nabywca_skrocona", "nabywca_pelna", "nabywca_adres", "nabywca_kod", "nabywca_miasto", "nabywca_nip",
    "nabywca_regon", "nabywca_kraj", "nabywca_email", "odbiorca_skrocona", "odbiorca_pelna", "odbiorca_rola",
    "odbiorca_adres", "odbiorca_kod", "odbiorca_miasto", "odbiorca_nip", "odbiorca_regon", "odbiorca_kraj",
    "odbiorca_email", "wystawca", "konto_bankowe", "gtu", "metoda_kasowa",
)


def _source_is_fully_paid(conn, source) -> bool:
    if not source or source["rodzaj"] not in PAYMENT_TRIGGER_KINDS or source["cancelled_at"]:
        return False
    total = Decimal(str(source["kwota_brutto"]))
    paid = conn.execute(
        "SELECT COALESCE(SUM(kwota), 0) FROM faktury_platnosci WHERE faktura_id = %s", (source["id"],)
    ).fetchone()[0]
    return total > 0 and paid >= total - Decimal("0.009")


def create_draft_after_payment(conn, source_id: int) -> Optional[int]:
    """Po pełnej zapłacie proformy/faktury zaliczkowej tworzy roboczą fakturę zwykłą (raz na dokument)."""
    source = conn.execute("SELECT * FROM faktury WHERE id = %s FOR UPDATE", (source_id,)).fetchone()
    if not _source_is_fully_paid(conn, source):
        return None
    if conn.execute("""
        SELECT 1 FROM faktury WHERE dokument_zrodlowy_id = %s
        UNION ALL
        SELECT 1 FROM faktury_kosz WHERE restored_at IS NULL
          AND faktura_json->>'dokument_zrodlowy_id' = %s AND faktura_json->>'eksportowana' = '1'
        LIMIT 1
    """, (source_id, str(source_id))).fetchone():
        return None
    source = dict(source)
    columns = [c for c in _COPIED_COLUMNS if c in source]
    today = _now_date()
    cur = conn.execute(
        f"INSERT INTO faktury (miesiac, reczna, data_wystawienia, data_sprzedazy, termin_platnosci, status, rodzaj, "
        f"dokument_zrodlowy_id, {', '.join(columns)}) "
        f"VALUES (%s, 1, %s, %s, %s, 'robocza', 'faktura', %s, {', '.join('%s' for _ in columns)}) RETURNING id",
        (today[:7], today, today, today, source_id, *[source[c] for c in columns]),
    )
    return int(cur.fetchone()[0])


@office_endpoint('app.db.dao_invoices.create_or_update_invoice')
def create_or_update_invoice(
    firma_id: int,
    miesiac: str,
    pozycje: List[Dict[str, Any]],
    kwota_netto: float,
    kwota_brutto: float,
    existing_invoice_id: Optional[int] = None,
    expected_revision: Optional[int] = None,
) -> int:
    if not isinstance(miesiac, str) or len(miesiac) < 7:
        raise ValueError("Nieprawidłowy miesiąc. Oczekiwany format 'YYYY-MM'.")

    if not pozycje or not isinstance(pozycje, list):
        raise ValueError("Faktura musi zawierać co najmniej jedną pozycję.")

    conn = get_conn()
    cur = conn.cursor()

    pozycje = [normalize_position(p) for p in pozycje]
    kwota_netto, kwota_brutto = totals(pozycje)
    pozycje_json = json.dumps(pozycje, ensure_ascii=False)
    today = _now_date()
    termin = default_due_date(datetime.strptime(today, DATE_FMT).date()).strftime(DATE_FMT)

    try:
        cur.execute("SELECT id FROM firmy WHERE id = %s FOR UPDATE", (firma_id,))
        if existing_invoice_id:
            locked = cur.execute(
                "SELECT COALESCE(eksportowana, 0), revision FROM faktury WHERE id = %s FOR UPDATE", (existing_invoice_id,)
            ).fetchone()
            if locked and locked[0]:
                raise InvoiceLockedError(
                    "Faktura została już wystawiona. Zmiany wprowadź przez korektę."
                )
            if locked and expected_revision is not None and locked[1] != expected_revision:
                raise InvoiceConflictError('Faktura została zmieniona przez innego pracownika. Odśwież ją przed ponowieniem.')
            cur.execute(
                """
                UPDATE faktury
                SET kwota_netto = %s, kwota_brutto = %s, pozycje_json = %s,
                    updated_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS')
                WHERE id = %s
            """,
                (
                    round(kwota_netto, 2),
                    round(kwota_brutto, 2),
                    pozycje_json,
                    existing_invoice_id,
                ),
            )

            if cur.rowcount == 0:
                raise ValueError(f"Nie znaleziono faktury o id {existing_invoice_id}.")

            invoice_id = existing_invoice_id

        else:
            cur.execute(
                """
                INSERT INTO faktury (
                    firma_id, miesiac,
                    kwota_netto, kwota_brutto,
                    data_wystawienia, data_sprzedazy, termin_platnosci,
                    pozycje_json, eksportowana, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 0, to_char(now(), 'YYYY-MM-DD HH24:MI:SS'), to_char(now(), 'YYYY-MM-DD HH24:MI:SS')) RETURNING id
            """,
                (
                    firma_id,
                    miesiac,
                    round(kwota_netto, 2),
                    round(kwota_brutto, 2),
                    today,
                    today,
                    termin,
                    pozycje_json,
                ),
            )
            _new_id = cur.fetchone()[0]

            invoice_id = _new_id

        _sync_extra_service_allocations(conn, invoice_id, pozycje)
        _safe_commit(conn)
        return invoice_id

    except psycopg.IntegrityError as e:
        conn.rollback()
        raise ValueError(
            f"IntegrityError podczas zapisu faktury dla firmy {firma_id}, miesiac={miesiac}: {e}"
        )

    except ValueError:
        conn.rollback()
        raise

    except Exception as e:
        conn.rollback()
        raise

    finally:
        conn.close()


@office_endpoint('app.db.dao_invoices.validate_invoice_extra_services_ready')
def validate_invoice_extra_services_ready(invoice_ids: List[int], *, conn=None, lock: bool = False) -> None:
    """Sprawdza wykonanie czynności przed tworzeniem pliku eksportu faktur.

    Wystawianie powtarza kontrolę z blokadami w swojej transakcji. Preflight
    pozwala odrzucić niegotowy szkic jeszcze przed zapisem pliku XLSX.
    """
    if not invoice_ids:
        return
    own_connection = conn is None
    conn = conn or get_conn()
    cur = conn.cursor()
    try:
        placeholders = ",".join(["%s"] * len(invoice_ids))
        if lock:
            cur.execute(
                "SELECT uf.id FROM uslugi_dodatkowe_firma uf "
                "JOIN faktury_uslugi_dodatkowe a ON a.extra_service_row_id = uf.id "
                f"WHERE a.invoice_id IN ({placeholders}) ORDER BY uf.id FOR UPDATE OF uf", invoice_ids,
            ).fetchall()
            cur.execute(
                "SELECT z.id FROM zadania z WHERE z.id IN ("
                "SELECT uf.zadanie_id FROM uslugi_dodatkowe_firma uf "
                "JOIN faktury_uslugi_dodatkowe a ON a.extra_service_row_id = uf.id "
                f"WHERE a.invoice_id IN ({placeholders})) ORDER BY z.id FOR UPDATE", invoice_ids,
            ).fetchall()
        pending = cur.execute(
            "SELECT 1 FROM faktury_uslugi_dodatkowe a "
            "JOIN uslugi_dodatkowe_firma uf ON uf.id = a.extra_service_row_id "
            "JOIN zadania z ON z.id = uf.zadanie_id "
            "JOIN faktury f ON f.id = a.invoice_id "
            f"WHERE a.invoice_id IN ({placeholders}) AND COALESCE(f.eksportowana, 0) = 0 "
            "AND z.status != 'Zakończone' LIMIT 1", invoice_ids,
        ).fetchone()
        if pending:
            raise ValueError("Najpierw zakończ zadania czynności dodatkowych umieszczonych na fakturze.")
        archived = cur.execute(
            """SELECT i.pozycje_json, ARRAY(
                       SELECT a.extra_service_row_id FROM faktury_uslugi_dodatkowe a
                       JOIN uslugi_dodatkowe_firma uf ON uf.id = a.extra_service_row_id
                       WHERE uf.firma_id = i.firma_id AND uf.miesiac = i.miesiac AND a.trash_id IS NOT NULL
                   ) AS reserved
               FROM faktury i WHERE i.id = ANY(%s) AND i.eksportowana = 0""", (invoice_ids,),
        ).fetchall()
        if any(set(row['reserved']).intersection(
            item.get('extra_service_row_id') for item in decode_positions(row['pozycje_json']) if isinstance(item, dict)
        ) for row in archived):
            raise InvoiceLockedError("Czynność dodatkowa znajduje się na wystawionej fakturze w koszu.")
        _validate_annual_invoice_activities(conn, invoice_ids)
    finally:
        if own_connection:
            conn.close()


def _validate_annual_invoice_activities(conn, invoice_ids: List[int]) -> None:
    annual = conn.execute(
        """SELECT uf.id, uf.firma_id, uf.rozliczenie_limitu_rok, uf.ilosc, uf.fakturowac, i.pozycje_json
           FROM faktury_uslugi_dodatkowe a
           JOIN uslugi_dodatkowe_firma uf ON uf.id = a.extra_service_row_id
           JOIN faktury i ON i.id = a.invoice_id
           WHERE i.id = ANY(%s) AND COALESCE(i.eksportowana, 0) = 0 AND uf.rozliczenie_limitu_rok IS NOT NULL""",
        (invoice_ids,),
    ).fetchall()
    if not annual:
        return
    from app.reports.reports_logic import _annual_document_limit_companies

    companies_by_year = {}
    for row in annual:
        companies_by_year.setdefault(row['rozliczenie_limitu_rok'], set()).add(row['firma_id'])
    counts = {(year, company['id']): company for year, company_ids in companies_by_year.items()
              for company in _annual_document_limit_companies(conn, year, sorted(company_ids))}
    for row in annual:
        year = row['rozliczenie_limitu_rok']
        company = counts[year, row['firma_id']]
        excess = company['dokumenty_ponad_limit']
        quantities = [item.get('ilosc') for item in decode_positions(row['pozycje_json'])
                      if isinstance(item, dict) and item.get('extra_service_row_id') == row['id']]
        if company['missing_months'] or not excess or not row['fakturowac'] or row['ilosc'] != excess or quantities != [excess]:
            raise ValueError(f"Sprawdź roczny limit dokumentów firmy {company['nazwa']} za {year} "
                             "i zaktualizuj dopłatę przed wystawieniem faktury.")


@office_endpoint('app.db.dao_invoices.mark_exported')
def mark_exported(invoice_ids: List[int], pracownik_id: Optional[int] = None):
    if not invoice_ids:
        return
    if pracownik_id is not None and not can_manage_invoices(pracownik_id):
        raise PermissionError("Brak uprawnień do wystawiania faktur.")
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT pg_advisory_xact_lock(748202)")
        placeholders = ",".join(["%s"] * len(invoice_ids))
        # Use the same invoice -> allocation lock order as draft editing.
        cur.execute(f"SELECT id FROM faktury WHERE id IN ({placeholders}) ORDER BY id FOR UPDATE", invoice_ids)
        from app.invoices.invoice_identity import freeze_seller
        freeze_seller(conn, invoice_ids)
        validate_invoice_extra_services_ready(invoice_ids, conn=conn, lock=True)
        for invoice_id in sorted(set(invoice_ids)):
            row = conn.execute("SELECT cancelled_at FROM faktury WHERE id = %s", (invoice_id,)).fetchone()
            if not row or row[0]:
                raise InvoiceLockedError("Brak faktury lub faktura jest anulowana.")
            _assign_invoice_number(conn, invoice_id)
        params: List[Any] = list(invoice_ids)
        sql = (
            f"UPDATE faktury SET eksportowana = 1, status = 'wystawiona', data_eksportu = to_char(now(), 'YYYY-MM-DD HH24:MI:SS') "
            f"WHERE id IN ({placeholders})"
        )
        cur.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def archive_invoice_positions(conn: psycopg.Connection, invoice_row: Dict[str, Any]):
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO faktury_archiwum (
            faktura_id, firma_id, miesiac, pozycje_json, kwota_netto,
            kwota_brutto, archived_at, restore_manual, document_json
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
    """,
        (
            invoice_row.get("id"),
            invoice_row.get("firma_id"),
            invoice_row.get("miesiac"),
            invoice_row.get("pozycje_json"),
            invoice_row.get("kwota_netto"),
            invoice_row.get("kwota_brutto"),
            _now_datetime(),
            int(
                bool(invoice_row.get("firma_id"))
                and invoice_row.get("rodzaj", "faktura") == "faktura"
                and not invoice_row.get("reczna")
            ),
            json.dumps(dict(invoice_row), ensure_ascii=False, default=str),
        ),
    )
    _new_id = cur.fetchone()[0]


def _preserve_legacy_extra_services(conn: psycopg.Connection, invoice: Dict[str, Any]) -> None:
    """Przenosi do ewidencji usługi historycznie przypisane tylko do faktury.

    Nowe usługi są zapisywane bezpośrednio w uslugi_dodatkowe_firma.
    Przy usunięciu starych faktur odzyskujemy pozycje z usluga_id, których
    nie ma jeszcze w ewidencji. Nie kopiujemy zwykłych pozycji księgowych.
    """
    from collections import Counter

    firma_id = invoice.get("firma_id")
    miesiac = invoice.get("miesiac")
    if not firma_id or not miesiac:
        return

    try:
        positions = json.loads(invoice.get("pozycje_json") or "[]")
    except (TypeError, ValueError):
        positions = []
    if not isinstance(positions, list):
        positions = []

    service_positions = [p for p in positions if isinstance(p, dict) and p.get("usluga_id")]
    if not service_positions:
        # Starsze wersje potrafiły przechowywać pozycję wyłącznie w faktury_pozycje.
        rows = conn.execute(
            """
            SELECT usluga_id, ilosc, cena_netto, wartosc_netto, jednostka
            FROM faktury_pozycje
            WHERE (invoice_id = %s OR faktura_id = %s) AND usluga_id IS NOT NULL
            """, (invoice["id"], invoice["id"]),
        ).fetchall()
        service_positions = [dict(row) for row in rows]

    existing = conn.execute(
        """
        SELECT usluga_id, ilosc, cena_netto
        FROM uslugi_dodatkowe_firma
        WHERE firma_id = %s AND miesiac = %s AND fakturowac = 1
        """, (firma_id, miesiac),
    ).fetchall()

    def key(usluga_id, quantity, unit_price):
        return (int(usluga_id), round(float(quantity), 2), round(float(unit_price), 2))

    stored = Counter(key(row["usluga_id"], row["ilosc"], row["cena_netto"]) for row in existing)
    for item in service_positions:
        try:
            usluga_id = int(item["usluga_id"])
            quantity = float(item.get("ilosc") or 0)
            price = item.get("cena_netto")
            if price is None or price == "":
                price = float(item.get("netto") or item.get("wartosc_netto") or 0) / quantity
            price = float(price)
            if quantity <= 0:
                continue
            signature = key(usluga_id, quantity, price)
        except (ValueError, TypeError, ZeroDivisionError):
            continue

        if stored[signature]:
            stored[signature] -= 1
            continue
        # Sprawdzamy istniejący wpis w katalogu, nie tworzymy usług w ciemno.
        if not conn.execute(
            "SELECT 1 FROM uslugi_dodatkowe WHERE id = %s", (usluga_id,)
        ).fetchone():
            continue
        conn.execute(
            """
            INSERT INTO uslugi_dodatkowe_firma
                (firma_id, miesiac, usluga_id, ilosc, cena_netto, fakturowac, jednostka)
            VALUES (%s, %s, %s, %s, %s, 1, %s)
            """,
            (firma_id, miesiac, usluga_id, quantity, price, item.get("jednostka") or "szt."),
        )


@office_endpoint('app.db.dao_invoices.delete_invoice_keep_positions')
def delete_invoice_keep_positions(invoice_id: int) -> bool:
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT pg_advisory_xact_lock(748202)")
        cur.execute("SELECT * FROM faktury WHERE id = %s FOR UPDATE", (invoice_id,))
        row = cur.fetchone()
        if not row:
            return False

        invoice = dict(row)
        archive_invoice_positions(conn, invoice)
        _preserve_legacy_extra_services(conn, invoice)

        cur.execute("DELETE FROM faktury_pozycje WHERE invoice_id = %s", (invoice_id,))
        cur.execute("DELETE FROM faktury WHERE id = %s", (invoice_id,))
        if not invoice.get('eksportowana'):
            cur.execute("DELETE FROM invoice_number_ledger WHERE invoice_id=%s", (invoice_id,))
        conn.commit()
        return True

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()


@office_endpoint('app.db.dao_invoices.generate_monthly_invoices_for_month')
def generate_monthly_invoices_for_month(miesiac: str) -> Dict[str, List[Tuple[int, Any]]]:
    report = {"generated": [], "skipped": [], "errors": []}

    conn = get_conn()
    cur = conn.cursor()

    try:
        cur.execute(
            "SELECT id, nazwa, glowny_cennik, limit_dokumentow, zdrowotna, cena_netto_ksiegowosc, wliczac_zdrowotna, fakturowac, fakturowac_ksiegowosc, stala_kwota_ksiegowosc, forma_dzialalnosci, vat_czynny FROM firmy"
        )
        firms_rows = cur.fetchall()
        firms = [dict(r) for r in firms_rows]

        cur.execute(
            "SELECT DISTINCT firma_id FROM faktury WHERE miesiac = %s AND rodzaj = 'faktura' AND COALESCE(reczna, 0) = 0",
            (miesiac,),
        )
        invoiced_ids = {r[0] for r in cur.fetchall()}

        for firma in firms:
            fid = firma["id"]
            fakturowac_flag = bool(firma.get("fakturowac", 0))

            if fid in invoiced_ids:
                report["skipped"].append((fid, "Faktura już istnieje"))
                continue

            if not fakturowac_flag:
                report["skipped"].append((fid, "fakturowac=0"))
                continue

            stala_ks = float(firma.get("stala_kwota_ksiegowosc") or 0.0)
            klucz = firma.get("glowny_cennik")
            ccur = conn.cursor()
            ccur.execute(
                "SELECT cena_netto_ksiegowosc, zdrowotna, netto FROM cenniki WHERE klucz = %s",
                (klucz,),
            )
            crow_row = ccur.fetchone()
            if not crow_row and stala_ks <= 0:
                report["skipped"].append((fid, "Brak cennika - pominięto"))
                continue
            crow = dict(crow_row) if crow_row else {}

            cena_netto_ks = stala_ks or float(firma.get("cena_netto_ksiegowosc") or 0.0) or float(crow.get("cena_netto_ksiegowosc") or 0.0)
            zdrowotna_val = float(crow.get("zdrowotna") or 0.0)
            netto_total = float(crow.get("netto") or 0.0)

            pozycje: List[Dict[str, Any]] = []
            wliczaj_zdrowotna = bool(firma.get("wliczac_zdrowotna", 0)) and stala_ks <= 0
            zdrowotna_val = 0.0 if stala_ks > 0 else (float(firma.get("zdrowotna") or 0.0) or zdrowotna_val)
            from app.db.dao_companies import count_zdrowotna_units
            zdrowotna_sztuk = count_zdrowotna_units(fid)

            from app.db.dao_app_settings import get_setting
            vat_txt = str(get_setting("ksiegowosc_domyslny_vat") or "23").replace("%", "").strip()
            try:
                vat_rate = float(vat_txt)
            except ValueError:
                vat_rate = 23.0
            vat_mult = 1 + vat_rate / 100
            vat_str = f"{vat_rate:g}"

            if wliczaj_zdrowotna:
                podstawa = round(cena_netto_ks, 2)
                pozycje.append(
                    {
                        "opis": "Księgowość (miesięczna) - podstawowa opłata",
                        "ilosc": 1,
                        "cena_netto": podstawa,
                        "stawka_vat": vat_str,
                        "wartosc_netto": podstawa,
                        "wartosc_brutto": round(podstawa * vat_mult, 2),
                    }
                )
            else:
                pozycje.append(
                    {
                        "opis": "Księgowość (miesięczna) - podstawa",
                        "ilosc": 1,
                        "cena_netto": round(cena_netto_ks, 2),
                        "stawka_vat": vat_str,
                        "wartosc_netto": round(cena_netto_ks, 2),
                        "wartosc_brutto": round(cena_netto_ks * vat_mult, 2),
                    }
                )
                if zdrowotna_val > 0:
                    zdr_netto = round(zdrowotna_val * zdrowotna_sztuk, 2)
                    pozycje.append(
                        {
                            "opis": "Składka zdrowotna (miesięczna)",
                            "ilosc": zdrowotna_sztuk,
                            "cena_netto": round(zdrowotna_val, 2),
                            "stawka_vat": vat_str,
                            "wartosc_netto": zdr_netto,
                            "wartosc_brutto": round(zdr_netto * vat_mult, 2),
                        }
                    )

            total_netto = round(sum(p["wartosc_netto"] for p in pozycje), 2)
            total_brutto = round(sum(p["wartosc_brutto"] for p in pozycje), 2)
            invoice_id = create_or_update_invoice(fid, miesiac, pozycje, total_netto, total_brutto)
            report["generated"].append((fid, invoice_id))

        return report

    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Lista, edycja, korekty i KSeF
# ---------------------------------------------------------------------------
INVOICE_BUYER_NAME_SQL = """COALESCE(NULLIF(TRIM(c.nazwa_skrocona), ''), NULLIF(TRIM(f.nabywca_skrocona), ''),
    NULLIF(TRIM(k.nazwa), ''), NULLIF(TRIM(f.nabywca_pelna), ''), c.nazwa, '?')"""
INVOICE_LIST_SQL = f"""
    SELECT f.id, f.firma_id, f.kontrahent_id, f.reczna, f.revision,
           COALESCE(NULLIF(f.nabywca_pelna, ''), c.nazwa, k.nazwa, '?') AS firma_nazwa,
           {INVOICE_BUYER_NAME_SQL} AS nazwa_skrocona,
           {company_label_sql('c', INVOICE_BUYER_NAME_SQL)} AS nazwa_wyswietlana,
           f.miesiac, f.rodzaj, f.numer, f.status,
           f.status, f.cancelled_at, f.kwota_netto, f.kwota_brutto, f.data_wystawienia, f.data_sprzedazy,
           f.termin_platnosci, f.eksportowana, f.data_eksportu, f.ksef_numer, f.ksef_status, f.ksef_srodowisko_wysylki, f.ksef_nip_wysylki, f.invoice_email_status,
           f.ksef_paid_in_full,
           f.invoice_email_status = 'sent' AND NULLIF(f.invoice_email_error, '') IS NOT NULL AS invoice_email_copy_warning,
           f.korygowana_faktura_id, f.przyczyna_korekty
    FROM faktury f
    LEFT JOIN firmy c ON c.id = f.firma_id
    LEFT JOIN kontrahenci k ON k.id = f.kontrahent_id
"""


@office_endpoint('app.db.dao_invoices.can_access_invoice')
def can_access_invoice(pracownik_id: Optional[int], firma_id: Optional[int]) -> bool:
    # Office invoices include manual contractors, individuals and archived company snapshots.
    # Their access follows the invoice module, not the separate payments/finance capability.
    return can_manage_invoices(pracownik_id)


@office_endpoint('app.db.dao_invoices.list_invoices')
def list_invoices(
    pracownik_id: Optional[int],
    wystawione: Optional[bool],
    miesiac: Optional[str] = None,
    firma_id: Optional[int] = None,
    kontrahent_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Widoczne faktury: robocze (False), wystawione (True) lub obie grupy (None)."""
    where = ["TRUE"]
    params: List[Any] = []
    if wystawione is not None:
        where.append("COALESCE(f.eksportowana, 0) = %s")
        params.append(1 if wystawione else 0)
    if miesiac:
        where.append("f.miesiac LIKE %s" if len(miesiac) == 4 else "f.miesiac = %s")
        params.append(miesiac + "-%" if len(miesiac) == 4 else miesiac)
    if firma_id:
        where.append("f.firma_id = %s")
        params.append(firma_id)
    if kontrahent_id:
        where.append("f.kontrahent_id = %s")
        params.append(kontrahent_id)
    if not can_manage_invoices(pracownik_id):
        return []
    # Sortowanie A-Z po nazwie skróconej w obu zakładkach (robocze i wystawione).
    order = f"LOWER({INVOICE_BUYER_NAME_SQL}) ASC, f.id ASC"
    conn = get_conn()
    try:
        rows = conn.execute(f"{INVOICE_LIST_SQL} WHERE {' AND '.join(where)} ORDER BY {order}", params).fetchall()
        source_ids = [row['id'] for row in rows if row['eksportowana'] and row['rodzaj'] in PAYMENT_TRIGGER_KINDS]
        from app.db.dao_payments import _final_balances_by_source

        final_balances = _final_balances_by_source(conn, source_ids)
        invoices = [_row_to_dict(row) for row in rows]
        for invoice in invoices:
            if invoice['id'] in final_balances:
                invoice['source_final_balance'] = final_balances[invoice['id']]
        return invoices
    finally:
        conn.close()


@office_endpoint('app.db.dao_invoices.get_invoice_positions')
def get_invoice_positions(invoice_id: int) -> List[Dict[str, Any]]:
    invoice = get_invoice_by_id(invoice_id)
    return decode_positions(invoice.get("pozycje_json")) if invoice else []


@office_endpoint('app.db.dao_invoices.update_invoice_draft')
def update_invoice_draft(
    invoice_id: int,
    pozycje: List[Dict[str, Any]],
    numer: Optional[str] = None,
    data_wystawienia: Optional[str] = None,
    data_sprzedazy: Optional[str] = None,
    termin_platnosci: Optional[str] = None,
    przyczyna_korekty: Optional[str] = None,
    podstawa_zwolnienia: Optional[str] = None,
    opis_dodatkowy: Optional[str] = None,
    expected_revision: Optional[int] = None,
    actor_id: Optional[int] = None,
) -> Tuple[float, float]:
    """Zapisuje pozycje i nagłówek roboczej faktury; zwraca (netto, brutto)."""
    invoice = get_invoice_by_id(invoice_id)
    if not invoice:
        raise ValueError(f"Nie znaleziono faktury o id {invoice_id}.")
    if actor_id is not None and not can_access_invoice(actor_id, invoice.get('firma_id')):
        raise PermissionError('Brak dostępu do obsługi faktur.')
    if invoice.get("eksportowana"):
        raise InvoiceLockedError("Faktura została już wystawiona. Zmiany wprowadź przez korektę.")
    if expected_revision is None:
        expected_revision = invoice['revision']
    normalized = [normalize_position(p) for p in pozycje]
    if not normalized:
        raise ValueError("Faktura musi zawierać co najmniej jedną pozycję.")
    netto, brutto = totals(normalized)
    conn = get_conn()
    try:
        conn.execute("SELECT pg_advisory_xact_lock(748202)")
        _reserve_number(conn, invoice_id, (numer or "").strip())
        # Row lock and guarded UPDATE serialize edits with issuance.
        locked = conn.execute("SELECT * FROM faktury WHERE id = %s FOR UPDATE", (invoice_id,)).fetchone()
        if not locked or locked["eksportowana"]:
            raise InvoiceLockedError("Faktura została już wystawiona. Zmiany wprowadź przez korektę.")
        if locked['revision'] != expected_revision:
            raise InvoiceConflictError('Faktura została zmieniona przez innego pracownika. Twoje zmiany pozostają w edytorze. Porównaj je z aktualną fakturą przed ponownym zapisem.')
        invoice = dict(locked)
        description = (opis_dodatkowy if opis_dodatkowy is not None else invoice.get("opis_dodatkowy") or "").strip() or None
        write_description = "opis_dodatkowy" in invoice
        if description and not write_description:
            raise ValueError("Baza Biuro wymaga migracji, aby zapisać dodatkowy opis faktury.")
        description_sql = "opis_dodatkowy = %s," if write_description else ""
        updated = conn.execute(
            f"""
            UPDATE faktury
            SET pozycje_json = %s, kwota_netto = %s, kwota_brutto = %s, numer = %s,
                data_wystawienia = %s, data_sprzedazy = %s, termin_platnosci = %s,
                przyczyna_korekty = %s, podstawa_zwolnienia = %s, {description_sql}
                updated_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS')
            WHERE id = %s AND COALESCE(eksportowana, 0) = 0 RETURNING id
            """,
            (
                json.dumps(normalized, ensure_ascii=False), netto, brutto, (numer or "").strip() or None,
                data_wystawienia, data_sprzedazy, termin_platnosci,
                przyczyna_korekty if invoice.get("rodzaj") == "korekta" else invoice.get("przyczyna_korekty"),
                podstawa_zwolnienia if podstawa_zwolnienia is not None else invoice.get("podstawa_zwolnienia"),
                *((description,) if write_description else ()),
                invoice_id,
            ),
        )
        if not updated.fetchone():
            raise InvoiceLockedError("Faktura została już wystawiona.")
        _sync_extra_service_allocations(conn, invoice_id, normalized)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return netto, brutto


def _delete_invoice_preserving_services(invoice_id: int, *, draft_only: bool) -> None:
    conn = get_conn()
    try:
        conn.execute("SELECT pg_advisory_xact_lock(748202)")
        row = conn.execute("SELECT * FROM faktury WHERE id = %s FOR UPDATE", (invoice_id,)).fetchone()
        if not row:
            return
        invoice = dict(row)
        if draft_only and invoice.get("eksportowana"):
            raise InvoiceLockedError("Wystawionej faktury nie można usunąć. Utwórz korektę.")
        if conn.execute("SELECT 1 FROM faktury_platnosci WHERE faktura_id = %s OR source_correction_id = %s LIMIT 1", (invoice_id, invoice_id)).fetchone():
            raise InvoiceLockedError("Faktura ma zapisane płatności. Nie można usunąć historii jej rozliczeń.")
        if invoice.get("ksef_numer") or invoice.get("ksef_status") in (
            "wysylanie", "oczekuje", "do_sprawdzenia", "przyjeta"
        ):
            raise InvoiceLockedError("Faktura została wysłana do KSeF lub oczekuje na wynik. Nie można jej usunąć.")
        archive_invoice_positions(conn, invoice)
        _preserve_legacy_extra_services(conn, invoice)
        # Usunięcie nagłówka kasuje powiązane faktury_pozycje przez ON DELETE
        # CASCADE, ale nie dotyka odrębnej ewidencji uslugi_dodatkowe_firma.
        if not invoice.get('eksportowana'):
            conn.execute("DELETE FROM invoice_number_ledger WHERE invoice_id=%s", (invoice_id,))
        conn.execute("DELETE FROM faktury WHERE id = %s", (invoice_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def _delete_dodatkowe(invoice_id: int, *, draft_only: bool) -> None:
    _delete_invoice_preserving_services(invoice_id, draft_only=draft_only)


@office_endpoint('app.db.dao_invoices.delete_issued_invoice')
def delete_issued_invoice(invoice_id: int) -> None:
    """Wycofuje dokument, pozostawiając wszystkie zarejestrowane usługi dodatkowe."""
    invoice = get_invoice_by_id(invoice_id)
    if invoice and (invoice.get("ksef_numer") or invoice.get("ksef_status") in ("wysylanie", "oczekuje", "do_sprawdzenia", "przyjeta")):
        raise InvoiceLockedError("Faktura KSeF wymaga korekty.")
    with get_conn() as conn:
        if conn.execute("SELECT 1 FROM faktury_platnosci WHERE faktura_id = %s OR source_correction_id = %s", (invoice_id, invoice_id)).fetchone():
            raise InvoiceLockedError("Faktura ma historię płatności; nie można jej usunąć.")
    raise InvoiceLockedError("Wystawionej faktury nie można usunąć. Użyj anulowania lub korekty.")


@office_endpoint('app.db.dao_invoices.delete_draft_invoice')
def delete_draft_invoice(invoice_id: int) -> None:
    """Usuwa roboczą fakturę bez usuwania ewidencji usług dodatkowych."""
    _delete_invoice_preserving_services(invoice_id, draft_only=True)

@office_endpoint('app.db.dao_invoices.delete_dodatkowe')
def delete_dodatkowe(invoice_id: int) -> None:
    """Usuwa roboczą fakturę bez usuwania ewidencji usług dodatkowych."""
    _delete_dodatkowe(invoice_id, draft_only=True)


@office_endpoint('app.db.dao_invoices.create_correction')
def create_correction(invoice_id: int, przyczyna: str = "", *, actor_id: Optional[int] = None) -> int:
    """Tworzy roboczą korektę wystawionej faktury (pozycje 'do zera', do edycji)."""
    original = get_invoice_by_id(invoice_id)
    if not original:
        raise ValueError(f"Nie znaleziono faktury o id {invoice_id}.")
    if actor_id is not None and not can_access_invoice(actor_id, original.get('firma_id')):
        raise PermissionError('Brak dostępu do obsługi faktur.')
    if not original.get("eksportowana"):
        raise ValueError("Korektę można wystawić tylko do wystawionej faktury. Roboczą fakturę po prostu edytuj.")
    if original.get("cancelled_at"):
        raise InvoiceLockedError("Anulowana faktura nie wymaga korekty.")
    positions = reverse_positions(get_invoice_positions(invoice_id))
    netto, brutto = totals(positions)
    today = _now_date()
    columns = [
        "nabywca_skrocona", "nabywca_pelna", "nabywca_adres", "nabywca_kod", "nabywca_miasto",
        "nabywca_nip", "nabywca_regon", "nabywca_kraj", "nabywca_email", "wystawca",
        "konto_bankowe", "gtu", "metoda_kasowa", "wyslij_do_ksef", "wyslij_do_kontrahenta", "podstawa_zwolnienia",
    ]
    conn = get_conn()
    try:
        cur = conn.execute(
            f"""
            INSERT INTO faktury (
                firma_id, kontrahent_id, reczna, miesiac, kwota_netto, kwota_brutto, data_wystawienia, data_sprzedazy,
                termin_platnosci, pozycje_json, eksportowana, status, rodzaj,
                korygowana_faktura_id, przyczyna_korekty, {', '.join(columns)}
            )
            SELECT firma_id, kontrahent_id, reczna, miesiac, %s, %s, %s, %s, %s, %s, 0, 'robocza', 'korekta', id, %s,
                   {', '.join(columns)}
            FROM faktury WHERE id = %s RETURNING id
            """,
            (netto, brutto, today, today, original.get("termin_platnosci") or today,
             json.dumps(positions, ensure_ascii=False), przyczyna or "", invoice_id),
        )
        new_id = cur.fetchone()[0]
        conn.commit()
        return int(new_id)
    finally:
        conn.close()


@office_endpoint('app.db.dao_invoices.set_ksef_number')
def set_ksef_number(invoice_id: int, ksef_numer: str) -> None:
    ksef_numer = (ksef_numer or "").strip()
    if ksef_numer.casefold() in {"nan", "none", "null", "<na>", "n/a"}:
        ksef_numer = ""
    conn = get_conn()
    try:
        conn.execute(
            "UPDATE faktury SET ksef_numer = %s, ksef_data = CASE WHEN %s = '' THEN NULL ELSE to_char(now(), 'YYYY-MM-DD HH24:MI:SS') END, "
            "updated_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS') WHERE id = %s",
            (ksef_numer or None, ksef_numer, invoice_id),
        )
        conn.commit()
    finally:
        conn.close()

@office_endpoint('app.db.dao_invoices.list_issued_without_ksef')
def list_issued_without_ksef() -> List[Dict[str, Any]]:
    """Wystawione faktury bez numeru KSeF, z NIP-em firmy, do dopasowania po firmie i kwocie."""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT f.id, f.numer, f.miesiac, f.kwota_brutto, f.firma_id, COALESCE(fi.nip, f.nabywca_nip) AS firma_nip "
            "FROM faktury f LEFT JOIN firmy fi ON fi.id = f.firma_id "
            "WHERE COALESCE(f.eksportowana, 0) = 1 AND COALESCE(f.ksef_numer, '') = '' AND f.rodzaj <> 'proforma' "
            "ORDER BY f.miesiac, f.id"
        ).fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


def _assign_invoice_number(conn, invoice_id: int) -> str:
    conn.execute("SELECT pg_advisory_xact_lock(748202)")
    row = conn.execute("SELECT * FROM faktury WHERE id = %s FOR UPDATE", (invoice_id,)).fetchone()
    if row is None:
        raise ValueError("Nie znaleziono faktury.")
    if not row["eksportowana"] and row["dokument_zrodlowy_id"] is not None:
        source = conn.execute(
            "SELECT id, rodzaj, kwota_brutto, cancelled_at FROM faktury WHERE id = %s FOR UPDATE",
            (row["dokument_zrodlowy_id"],),
        ).fetchone()
        if not _source_is_fully_paid(conn, source):
            raise InvoiceLockedError("Najpierw rozlicz w całości proformę lub fakturę zaliczkową.")
    numer = (row["numer"] or "").strip()
    if not numer:
        issued = datetime.strptime(str(row["data_wystawienia"] or _now_date())[:10], DATE_FMT)
        prefix = {"korekta": "FKOR", "zaliczkowa": "FZAL", "proforma": "PRO"}.get(row["rodzaj"], "FV")
        from app.invoices.numbering import KEY, DEFAULT, compile_pattern, render, series_template
        setting = conn.execute("SELECT wartosc FROM app_settings WHERE klucz=%s", (KEY,)).fetchone()
        template = setting[0] if setting and setting[0] else DEFAULT
        template = series_template(template, row["rodzaj"])
        pattern = compile_pattern(template, prefix, issued)
        _release_trashed_numbers(conn)
        existing = conn.execute(
            "SELECT numer FROM invoice_number_ledger UNION "
            "SELECT numer FROM faktury WHERE cancelled_at IS NULL"
        ).fetchall()
        used = [int(m.group("number")) for r in existing if (m := pattern.match(r[0] or ""))]
        numer = render(template, prefix, issued, max(used, default=0) + 1)
    if row["cancelled_at"]:
        raise InvoiceLockedError("Anulowanej faktury nie można ponownie wystawić.")
    _reserve_number(conn, invoice_id, numer)
    conn.execute("UPDATE faktury SET numer = %s WHERE id = %s", (numer, invoice_id))
    return numer


def _reserve_number(conn, invoice_id, numer):
    if not numer:
        return
    conn.execute("SELECT pg_advisory_xact_lock(748202)")
    existing = conn.execute("SELECT invoice_id FROM invoice_number_ledger WHERE numer = %s", (numer,)).fetchone()
    duplicate = conn.execute(
        "SELECT id FROM faktury WHERE numer = %s AND id <> %s AND cancelled_at IS NULL",
        (numer, invoice_id),
    ).fetchone()
    if duplicate or (existing and existing[0] != invoice_id):
        raise ValueError("Ten numer faktury jest już zajęty lub był używany wcześniej.")
    conn.execute("INSERT INTO invoice_number_ledger(numer, invoice_id) VALUES (%s, %s) ON CONFLICT DO NOTHING", (numer, invoice_id))


@office_endpoint('app.db.dao_invoices.assign_invoice_number')
def assign_invoice_number(invoice_id: int) -> Optional[str]:
    with get_conn() as conn:
        return _assign_invoice_number(conn, invoice_id)


@office_endpoint('app.db.dao_invoices.set_invoice_number')
def set_invoice_number(invoice_id: int, numer: str) -> None:
    with get_conn() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(748202)")
        row = conn.execute("SELECT eksportowana FROM faktury WHERE id = %s FOR UPDATE", (invoice_id,)).fetchone()
        if not row or row[0]:
            raise InvoiceLockedError("Numer wystawionej faktury jest zablokowany.")
        _reserve_number(conn, invoice_id, numer.strip())
        conn.execute("UPDATE faktury SET numer = %s WHERE id = %s", (numer.strip() or None, invoice_id))


def _release_trashed_numbers(conn):
    # Only archived deletions explicitly known to have no submitted/accepted KSeF identity.
    conn.execute("""
        DELETE FROM invoice_number_ledger AS ledger
        USING faktury_kosz AS trash
        WHERE ledger.invoice_id=trash.faktura_id AND ledger.numer=trash.numer
          AND trash.restored_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM faktury WHERE id=ledger.invoice_id)
          AND NOT EXISTS (
              SELECT 1 FROM faktury_kosz AS history
              WHERE history.faktura_id=ledger.invoice_id
                AND (COALESCE(history.ksef_numer, '')<>''
                     OR COALESCE(history.faktura_json->>'ksef_numer', '')<>''
                     OR history.faktura_json->>'ksef_status'
                        IN ('wysylanie', 'oczekuje', 'do_sprawdzenia', 'przyjeta'))
          )
    """)


@office_endpoint('app.db.dao_invoices.trash_invoice')
def trash_invoice(invoice_id: int, actor_id: int) -> None:
    """Przenosi fakturę (także wystawioną lub z KSeF) do kosza; tylko administrator."""
    if not is_administrator(actor_id):
        raise PermissionError("Tylko administrator może usuwać faktury do kosza.")
    with get_conn() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(748202)")
        row = conn.execute("SELECT * FROM faktury WHERE id = %s FOR UPDATE", (invoice_id,)).fetchone()
        if not row:
            raise ValueError("Nie znaleziono faktury.")
        if _has_invoice_payments(conn, row):
            raise InvoiceLockedError("Faktura ma zapisane płatności. Najpierw cofnij rozliczenia.")
        if conn.execute(
            "SELECT 1 FROM faktury WHERE dokument_zrodlowy_id = %s LIMIT 1",
            (invoice_id,),
        ).fetchone():
            raise InvoiceLockedError("Dokument źródłowy jest powiązany z fakturą końcową.")
        if row['eksportowana'] and row['firma_id'] is not None:
            _backfill_extra_service_allocations(conn, row['firma_id'], row['miesiac'])
        trash_id = conn.execute(
            "INSERT INTO faktury_kosz (faktura_id, firma_id, miesiac, numer, ksef_numer, faktura_json, pozycje_json, deleted_by) "
            "SELECT f.id, f.firma_id, f.miesiac, f.numer, f.ksef_numer, to_jsonb(f) || "
            "jsonb_build_object('linked_correction_ids', ARRAY(SELECT c.id FROM faktury c WHERE c.korygowana_faktura_id = f.id)), "
            "(SELECT COALESCE(jsonb_agg(to_jsonb(p)), '[]'::jsonb) FROM faktury_pozycje p "
            " WHERE p.faktura_id = f.id OR p.invoice_id = f.id), %s FROM faktury f WHERE f.id = %s RETURNING id",
            (actor_id, invoice_id),
        ).fetchone()[0]
        if row['eksportowana']:
            conn.execute('UPDATE faktury_uslugi_dodatkowe SET invoice_id = NULL, trash_id = %s WHERE invoice_id = %s',
                         (trash_id, invoice_id))
        # Keep even legacy/directly imported KSeF document numbers reserved.
        if row['ksef_numer'] or row['ksef_status'] in ('wysylanie', 'oczekuje', 'do_sprawdzenia', 'przyjeta'):
            _reserve_number(conn, invoice_id, row['numer'])
        conn.execute("SELECT set_config('biuro.trash_delete', '1', true)")
        conn.execute("DELETE FROM faktury WHERE id = %s", (invoice_id,))
        _release_trashed_numbers(conn)
        conn.execute(
            "INSERT INTO audit_log(tabela, rekord_id, akcja, uzytkownik_id, szczegoly) "
            "VALUES ('faktury', %s, 'kosz', %s, %s)",
            (invoice_id, actor_id, f"{row['numer'] or '(bez numeru)'} {row['ksef_numer'] or ''}".strip()),
        )


@office_endpoint('app.db.dao_invoices.list_trashed_invoices')
def list_trashed_invoices(actor_id: int) -> List[Dict[str, Any]]:
    if not is_administrator(actor_id):
        raise PermissionError("Tylko administrator ma dostęp do kosza faktur.")
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT k.id, k.faktura_id, k.firma_id, k.miesiac, k.numer, k.ksef_numer, k.deleted_at, "
            "COALESCE(NULLIF(f.nazwa_skrocona, ''), f.nazwa) AS firma "
            "FROM faktury_kosz k LEFT JOIN firmy f ON f.id = k.firma_id "
            "WHERE k.restored_at IS NULL ORDER BY k.id DESC").fetchall()]


@office_endpoint('app.db.dao_invoices.restore_trashed_invoice')
def restore_trashed_invoice(trash_id: int, actor_id: int) -> int:
    """Przywraca fakturę z kosza z oryginalnym id, numerem i pozycjami."""
    if not is_administrator(actor_id):
        raise PermissionError("Tylko administrator może przywracać faktury.")
    with get_conn() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(748202)")
        entry = conn.execute(
            "SELECT * FROM faktury_kosz WHERE id = %s AND restored_at IS NULL FOR UPDATE", (trash_id,)).fetchone()
        if not entry:
            raise ValueError("Pozycji nie ma w koszu.")
        try:
            with conn.transaction():
                try:
                    _reserve_number(conn, entry['faktura_id'], entry['numer'])
                except ValueError as exc:
                    raise InvoiceLockedError('Nie można przywrócić: numer został już wykorzystany przez inny dokument.') from exc
                archived = entry['faktura_json']
                source_id = archived.get('dokument_zrodlowy_id')
                if source_id and not conn.execute('SELECT 1 FROM faktury WHERE id = %s', (source_id,)).fetchone():
                    raise InvoiceLockedError("Najpierw przywróć dokument źródłowy faktury końcowej.")
                parent = archived.get('korygowana_faktura_id')
                if parent and not conn.execute(
                    'SELECT 1 FROM faktury WHERE id = %s', (parent,),
                ).fetchone():
                    # Preserve the parent in the archive until both documents are available.
                    archived = dict(archived, korygowana_faktura_id=None)
                restored = conn.execute(
                    """INSERT INTO faktury SELECT * FROM jsonb_populate_record(
                        NULL::faktury, '{"invoice_email_attempts": 0}'::jsonb || %s::jsonb)
                       RETURNING firma_id, kontrahent_id""",
                    (json.dumps(archived),)).fetchone()
                conn.execute(
                    """INSERT INTO faktury_pozycje
                       SELECT position.*
                       FROM faktury_kosz k
                       CROSS JOIN LATERAL jsonb_populate_recordset(
                           NULL::faktury_pozycje, COALESCE(NULLIF(k.pozycje_json, 'null'::jsonb), '[]'::jsonb)
                       ) position
                       WHERE k.id = %s""",
                    (trash_id,))
                if archived.get('eksportowana'):
                    service_ids = [item['extra_service_row_id'] for item in decode_positions(archived.get('pozycje_json'))
                                   if isinstance(item, dict) and item.get('extra_service_row_id')]
                    if service_ids and conn.execute("""
                        SELECT 1 FROM faktury_uslugi_dodatkowe
                        WHERE extra_service_row_id = ANY(%s) AND trash_id IS DISTINCT FROM %s LIMIT 1
                    """, (service_ids, trash_id)).fetchone():
                        raise InvoiceLockedError("Czynność dodatkowa z tej faktury jest już przypisana do innego dokumentu.")
                    conn.execute('UPDATE faktury_uslugi_dodatkowe SET invoice_id = %s, trash_id = NULL WHERE trash_id = %s',
                                 (entry['faktura_id'], trash_id))
                else:
                    _sync_extra_service_allocations(conn, entry['faktura_id'], decode_positions(archived.get('pozycje_json')))
                _restore_local_correction_links(conn, entry['faktura_id'])
                link_imported_corrections(conn, company_id=restored['firma_id'], contractor_id=restored['kontrahent_id'])
        except psycopg.errors.UniqueViolation:
            raise InvoiceLockedError(
                "Nie można przywrócić: istnieje już faktura o tym numerze lub robocza dla tej firmy i miesiąca.")
        conn.execute(
            "UPDATE faktury_kosz SET restored_at = to_char(now(), 'YYYY-MM-DD HH24:MI:SS') WHERE id = %s", (trash_id,))
        conn.execute(
            "INSERT INTO audit_log(tabela, rekord_id, akcja, uzytkownik_id, szczegoly) "
            "VALUES ('faktury', %s, 'przywrocenie', %s, %s)", (entry["faktura_id"], actor_id, entry["numer"] or ""))
        return int(entry["faktura_id"])


def _restore_local_correction_links(conn, restored_id):
    """Reconnect exact invoice IDs saved by the trash in either restore order."""
    conn.execute("""
        WITH latest AS (
            SELECT DISTINCT ON (faktura_id) faktura_id, faktura_json
            FROM faktury_kosz ORDER BY faktura_id, id DESC
        ), links AS (
            SELECT faktura_id AS correction_id, (faktura_json->>'korygowana_faktura_id')::integer AS original_id
            FROM latest WHERE faktura_json->>'korygowana_faktura_id' IS NOT NULL
            UNION
            SELECT correction.value::integer, faktura_id FROM latest
            CROSS JOIN LATERAL jsonb_array_elements_text(faktura_json->'linked_correction_ids') AS correction(value)
        ), matched AS (
            SELECT c.id, min(i.id) AS original_id FROM links
            JOIN faktury c ON c.id = links.correction_id
            JOIN faktury i ON i.id = links.original_id AND i.id <> c.id
              AND i.firma_id IS NOT DISTINCT FROM c.firma_id AND i.kontrahent_id IS NOT DISTINCT FROM c.kontrahent_id
            WHERE c.rodzaj = 'korekta' AND c.korygowana_faktura_id IS NULL AND i.cancelled_at IS NULL
            GROUP BY c.id HAVING count(*) = 1 AND (c.id = %s OR min(i.id) = %s)
        )
        UPDATE faktury c SET korygowana_faktura_id = matched.original_id FROM matched WHERE c.id = matched.id
    """, (restored_id, restored_id))


def _has_invoice_payments(conn, invoice):
    source_id = invoice['dokument_zrodlowy_id']
    if source_id is not None:
        conn.execute('SELECT id FROM faktury WHERE id = %s FOR UPDATE', (source_id,))
    return bool(invoice['ksef_paid_in_full'] or conn.execute(
        """SELECT 1 FROM faktury_platnosci
           WHERE faktura_id IN (%s, %s) OR source_correction_id = %s LIMIT 1""",
        (invoice['id'], source_id, invoice['id']),
    ).fetchone())


def link_imported_corrections(conn, *, company_id=None, contractor_id=None, ksef_numbers=None):
    """Resolve unambiguous original-invoice references saved from KSeF XML."""
    if ksef_numbers is not None:
        scope, value = "c.ksef_numer = ANY(%s)", ksef_numbers
    elif company_id is not None:
        scope, value = "c.firma_id = %s", company_id
    elif contractor_id is not None:
        scope, value = "c.kontrahent_id = %s", contractor_id
    else:
        return
    conn.execute(f"""
        WITH matched AS (
            SELECT c.id, min(i.id) AS original_id
            FROM faktury c
            JOIN faktury i ON (i.firma_id = c.firma_id OR i.kontrahent_id = c.kontrahent_id)
                 AND i.id <> c.id AND i.cancelled_at IS NULL AND i.rodzaj <> 'proforma'
                 AND CASE WHEN c.ksef_correction_origin ? 'ksef_number'
                          THEN i.ksef_numer = c.ksef_correction_origin->>'ksef_number'
                          ELSE lower(trim(i.numer)) = lower(c.ksef_correction_origin->>'number')
                               AND (NOT (c.ksef_correction_origin ? 'issue_date') OR
                                    i.data_wystawienia = c.ksef_correction_origin->>'issue_date')
                     END
            WHERE {scope} AND c.rodzaj = 'korekta' AND c.cancelled_at IS NULL
              AND c.korygowana_faktura_id IS NULL AND c.ksef_correction_origin <> '{{}}'::jsonb
            GROUP BY c.id HAVING count(*) = 1
        )
        UPDATE faktury c SET korygowana_faktura_id = m.original_id
        FROM matched m WHERE c.id = m.id AND c.korygowana_faktura_id IS NULL
    """, (value,))


@office_endpoint('app.db.dao_invoices.cancel_invoice')
def cancel_invoice(invoice_id: int, actor_id: int, reason: str) -> None:
    if not can_manage_invoices(actor_id):
        raise PermissionError("Brak uprawnień do anulowania faktur.")
    if not reason.strip():
        raise ValueError("Podaj przyczynę anulowania.")
    with get_conn() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(748202)")
        row = conn.execute("SELECT * FROM faktury WHERE id = %s FOR UPDATE", (invoice_id,)).fetchone()
        if not row or not row["eksportowana"]:
            raise InvoiceLockedError("Wybierz wystawioną fakturę.")
        if not can_access_invoice(actor_id, row["firma_id"]):
            raise PermissionError("Brak dostępu do wybranej faktury.")
        if row["cancelled_at"]:
            raise InvoiceLockedError("Faktura jest już anulowana.")
        if row["ksef_numer"] or row["ksef_status"] in ("wysylanie", "oczekuje", "do_sprawdzenia", "przyjeta"):
            raise InvoiceLockedError("Dokument KSeF wymaga korekty.")
        if _has_invoice_payments(conn, row):
            raise InvoiceLockedError("Faktura ma historię płatności. Użyj korekty.")
        if conn.execute("SELECT 1 FROM faktury WHERE dokument_zrodlowy_id = %s LIMIT 1", (invoice_id,)).fetchone():
            raise InvoiceLockedError("Dokument źródłowy jest powiązany z fakturą końcową.")
        archive_invoice_positions(conn, dict(row))
        # Snapshot z numerem zostaje w archiwum i audycie; sama faktura wraca do roboczych bez numeru.
        conn.execute("UPDATE faktury_archiwum SET restore_manual = 0 WHERE faktura_id = %s", (invoice_id,))
        conn.execute("SELECT set_config('biuro.cancel_revert', '1', true)")
        try:
            conn.execute(
                "UPDATE faktury SET numer = NULL, eksportowana = 0, status = 'robocza', data_eksportu = NULL "
                "WHERE id = %s", (invoice_id,))
        except psycopg.errors.UniqueViolation:
            raise InvoiceLockedError(
                "Dla tej firmy i miesiąca istnieje już inna faktura robocza. Usuń ją przed anulowaniem.")
        conn.execute(
            "DELETE FROM invoice_number_ledger WHERE numer = %s AND invoice_id = %s",
            (row["numer"], invoice_id),
        )
        conn.execute("INSERT INTO audit_log(tabela, rekord_id, akcja, uzytkownik_id, szczegoly) VALUES ('faktury', %s, 'anulowanie', %s, %s)",
                     (invoice_id, actor_id, f"{row['numer']}: {reason.strip()}"))
