"""Uzgadnianie wyciągów ING MT940 z fakturami: zatwierdzanie zawsze ręczne."""
from __future__ import annotations
from app.remote.boundary import endpoint as office_endpoint

import hashlib
import json
import logging
import re
import unicodedata
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from operator import index
from pathlib import Path
from time import perf_counter
from typing import Any
from zoneinfo import ZoneInfo

import mt940

from app.db.company_labels import company_label_sql

from app.db.dao_conn import get_conn
from app.db.dao_invoices import PAYMENT_TRIGGER_KINDS, can_access_invoice, create_draft_after_payment
from app.db.company_bank_account_schema import NORMALIZED_COMPANY_BANK_ACCOUNT
from app.db.query_index_schema import BANK_RECEIPTS, NORMALIZED_BANK_ACCOUNT
from app.db.review_fixes_schema import BANK_INVOICE_ELIGIBLE, INVOICE_REFERENCE
from app.security.authorization import can, is_administrator

logger = logging.getLogger(__name__)


class PaymentError(ValueError):
    pass


PAYABLE_KINDS = ("faktura", "zaliczkowa", "proforma", "korekta")
INVOICE_NUMBER_PREFIXES = ("FV", "FS", "FA", "FZAL", "PRO", "FKOR")
INVOICE_CHOICE_PAGE_SIZE = 2000
LAST_BANK_STATEMENT_IMPORT_DAY = 'last_bank_statement_import_day'
PREVIOUS_DAY_STATEMENT_IMPORT_DAY = 'previous_day_statement_import_day'
# Wpłata pozostaje na dokumencie źródłowym, ale zmniejsza też saldo faktury końcowej.
INVOICE_PAYMENT_MATCH = "(p.faktura_id = i.id OR p.faktura_id = i.dokument_zrodlowy_id)"


@office_endpoint('app.db.dao_payments.invoice_payment_total')
def invoice_payment_total(invoice):
    total = _money(str(invoice['kwota_brutto']))
    return abs(total) if invoice['rodzaj'] == 'korekta' else total


def _paid_amount(conn, invoice):
    source_id = invoice['dokument_zrodlowy_id']
    if source_id is not None:
        # Reverting or adding a source payment also locks that invoice.
        conn.execute('SELECT id FROM faktury WHERE id = %s FOR UPDATE', (source_id,))
    return conn.execute(
        'SELECT COALESCE(SUM(kwota), 0) FROM faktury_platnosci '
        'WHERE faktura_id IN (%s, %s) OR source_correction_id = %s',
        (invoice['id'], source_id, invoice['id']),
    ).fetchone()[0]


def _final_balances_by_source(conn, source_ids):
    if not source_ids:
        return {}
    rows = conn.execute("""
        SELECT DISTINCT ON (i.dokument_zrodlowy_id) i.dokument_zrodlowy_id,
               CAST(i.kwota_brutto AS NUMERIC(14,2)) - COALESCE((
                   SELECT SUM(p.kwota) FROM faktury_platnosci p WHERE p.faktura_id = i.id
               ), 0) AS balance
        FROM faktury i
        WHERE i.dokument_zrodlowy_id = ANY(%s) AND i.eksportowana = 1 AND i.cancelled_at IS NULL
        ORDER BY i.dokument_zrodlowy_id, i.id
    """, (source_ids,)).fetchall()
    return {row['dokument_zrodlowy_id']: row['balance'] for row in rows}


def _remaining_payment_balance(conn, invoice, *, paid=None):
    if paid is None:
        paid = _paid_amount(conn, invoice)
    total = invoice_payment_total(invoice)
    if invoice['rodzaj'] in PAYMENT_TRIGGER_KINDS:
        final_balances = _final_balances_by_source(conn, [invoice['id']])
        total = min(total, final_balances.get(invoice['id'], total))
    return total - paid


def _allowed(actor_id: int) -> bool:
    return bool(actor_id and (is_administrator(actor_id) or can(actor_id, "can_view_finances")))


def _money(text: str) -> Decimal:
    try:
        amount = Decimal(str(text).replace(" ", "").replace(",", "."))
        if not amount.is_finite() or amount != amount.quantize(Decimal("0.01")):
            raise PaymentError("Kwota musi być skończoną liczbą z najwyżej dwoma miejscami po przecinku.")
        return amount.quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError) as exc:
        raise PaymentError(f"Nieprawidłowa kwota przelewu: {text}") from exc

def _extract_invoice_number(text: str) -> str:
    for prefix in INVOICE_NUMBER_PREFIXES:
        m = re.search(rf"{prefix}[/\-][A-Z0-9/\-]+", text, re.IGNORECASE)
        if m:
            return m.group()

    return ""


def _invoice_reference(value):
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def bank_invoice_references(transfers):
    references = set()
    for transfer in transfers:
        title = str(transfer.get('tytul') or '')
        words = re.findall(r'\b[A-Z0-9]+(?:[/.-][A-Z0-9]+)*', title, flags=re.IGNORECASE | re.ASCII)
        references.update(_invoice_reference(word) for word in words if len(word) >= 5 and any(c.isdigit() for c in word))
        raw = str(transfer.get('opis_surowy') or '')
        references.update(_numbered_references(raw + ' ' + title))
    return sorted(references - {''})


def _numbered_references(text):
    return {_invoice_reference(value) for value in re.findall(
        rf'(?:\b|[~?>]\d{{2}})((?:{"|".join(INVOICE_NUMBER_PREFIXES)})[/-][A-Z0-9]+(?:[/-][A-Z0-9]+)*)',
        text, re.IGNORECASE,
    )}


def _normalize_account(value: Any) -> str:
    value = re.sub(r"[\s-]", "", str(value or "")).upper().lstrip("/")
    if value.startswith("PL"):
        value = value[2:]
    return value if re.fullmatch(r"\d{26}", value) else ""


def _transaction_hash(account: str, identity: list) -> str:
    return hashlib.sha256(json.dumps([account, *identity], ensure_ascii=False).encode("utf-8")).hexdigest()


def _transaction_hashes(account: str, identity: list) -> tuple[str, list[str]]:
    normalized = _normalize_account(account)
    if not normalized:
        return _transaction_hash(account, identity), []
    canonical = _transaction_hash(normalized, identity)
    # Older Biuro versions hashed the account as printed in the statement header.
    formats = {account, f"PL{normalized}", f"/PL{normalized}", f"/{normalized}"}
    aliases = [_transaction_hash(value, identity) for value in sorted(formats - {normalized})]
    return canonical, aliases


def _looks_like_address(text: str) -> bool:
    return bool(re.search(r"\b(?:ul|al|pl|os)\b\.?\s|\d", text, re.IGNORECASE))


def _description_details(raw_text: str) -> dict[str, str]:
    """Pola ING :86: (~, ? lub >); 20–25 to tytuł, 32 nazwa, 38 rachunek."""
    fields: dict[str, list[str]] = {}
    for match in re.finditer(r"[~?>](\d{2})(.*?)(?=[~?>]\d{2}|$)", raw_text, re.DOTALL):
        fields.setdefault(match[1], []).append(" ".join(match[2].split()))
    remittance = " ".join(part for code in ("20", "21", "22", "23", "24", "25", "26", "27", "28") for part in fields.get(code, []) if part)
    title = remittance if fields else " ".join(raw_text.split())
    # Niektóre starsze eksporty ING umieszczają opis z numerem faktury
    # w polu 00, a dalszą część tytułu w 20–28. Pole 00 zawierające
    # wyłącznie kod operacji (np. XX20PRZELEW) pozostaje pominięte.
    operation_text = " ".join(fields.get("00", []))
    if operation_text and _extract_invoice_number(operation_text):
        title = " ".join(part for part in (operation_text, remittance) if part)
    if re.fullmatch(r"\d{3}", title):
        title = ""
    contractor = ""
    for code in ("32", "33"):
        for part in fields.get(code, []):
            # Pole 33 bywa ciągiem dalszym nazwy, ale w części eksportów zawiera adres.
            if not part or (code == "33" and _looks_like_address(part)):
                continue
            # Nazwa bywa przecięta w środku wyrazu przy myślniku (np. "EM-" + "KA").
            contractor = f"{contractor}{part}" if contractor.endswith("-") else f"{contractor} {part}".strip()
    if not contractor:
        name = re.search(r"/(?:NAME|NAZWA)/(.+?)(?=/[A-Z]{2,8}/|$)", raw_text, re.IGNORECASE)
        contractor = " ".join(name[1].split()) if name else ""
    account = ""
    for code in ("38", "29", "31"):
        for candidate in fields.get(code, []):
            account = _normalize_account(candidate)
            if account:
                break
        if account:
            break
    nip_match = re.search(r"\bNIP\s*[:.]?\s*(?:PL\s*)?((?:\d[ \t-]?){9}\d)(?!\d)", raw_text, re.IGNORECASE)
    return {"title": title, "contractor": contractor, "contractor_account": account, "operation": operation_text,
            "contractor_nip": re.sub(r"\D", "", nip_match[1]) if nip_match else ""}

def bank_account_references(transfers):
    accounts = set()
    for row in transfers:
        account = row.get('kontrahent_rachunek')
        if not account:
            raw = str(row.get('opis_surowy') or row.get('tytul') or '')
            account = _description_details(raw)['contractor_account']
        if normalized := _normalize_account(account):
            accounts.add(normalized)
    return sorted(accounts)


@office_endpoint('app.db.dao_payments.parse_ing_mt940')
def parse_ing_mt940(raw: bytes, encoding: str | None = None) -> list[dict[str, Any]]:
    return _parse_ing_mt940(raw, encoding)[0]


def _mt940_closing_date(statement_source: str) -> date | None:
    closing = re.search(r"^:62F:[CD]([0-9]{6})[A-Z]{3}", statement_source, re.MULTILINE)
    if closing:
        try:
            return datetime.strptime(closing[1], "%y%m%d").date()
        except ValueError:
            pass
    return None


def _parse_ing_mt940(raw: bytes, encoding: str | None) -> tuple[list[dict[str, Any]], set[str], set[date]]:
    """Parser biblioteki mt-940 zachowuje walutę i rodzaj operacji.

    Każdy komunikat :20: parsujemy osobno, aby metadane kolejnego wyciągu
    nie zmieniały identyfikatora poprzednich operacji. Zapłaty wykorzystują
    datę księgowania (jeśli jest obecna); data waluty pozostaje w ewidencji.
    """
    source = None
    encodings = (encoding,) if encoding else ("utf-8-sig", "cp1250", "cp852")
    for selected_encoding in encodings:
        try:
            source = raw.decode(selected_encoding)
            # Znaki sterujące C1 oznaczają błędne kodowanie (np. CP852 odczytany jako Latin-2).
            if not encoding and re.search("[\x80-\x9f]", source):
                source = None
                continue
            break
        except UnicodeDecodeError:
            continue
        except LookupError as exc:
            raise PaymentError("Nieznane kodowanie wyciągu.") from exc
    if source is None:
        raise PaymentError("Nie można odczytać kodowania wyciągu MT940.")
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    result: list[dict[str, Any]] = []
    accounts = set()
    statement_dates = set()
    balance_only = False
    for statement_source in re.split(r"(?=^:20:)", source, flags=re.MULTILINE):
        closing_date = _mt940_closing_date(statement_source)
        if not re.search(r"^:61:", statement_source, flags=re.MULTILINE):
            header_account = re.search(r"^:25:(\S[^\n]*)", statement_source, re.MULTILINE)
            if header_account and all(re.search(tag, statement_source, re.MULTILINE) for tag in (
                r"^:20:", r"^:28C:\d", r"^:60[FM]:[CD]\d{6}[A-Z]{3}", r"^:62[FM]:[CD]\d{6}[A-Z]{3}",
            )):
                balance_only = True
                accounts.add(_normalize_account(header_account[1]))
                if closing_date:
                    statement_dates.add(closing_date)
            continue
        try:
            # Domyślny procesor biblioteki interpretuje '?' jako format niemiecki
            # i usuwa surowe dane. Pola ING rozdzielamy dopiero poniżej.
            statement = mt940.parse(statement_source, processors={"post_transaction_details": []})
            expected_count = len(re.findall(r"^:61:", statement_source, flags=re.MULTILINE))
            if len(statement) != expected_count:
                raise PaymentError("Nie wszystkie operacje :61: zostały poprawnie odczytane.")
            account = re.sub(r"\s+", "", str(statement.data.get("account_identification") or ""))
            statement_id = str(statement.data.get("statement_number") or "")
            sequence = str(statement.data.get("sequence_number") or "")
            if not account or not statement_id:
                raise PaymentError("Wyciąg wymaga rachunku :25: i numeru :28C:.")
            accounts.add(_normalize_account(account))
            if closing_date:
                statement_dates.add(closing_date)
            for ordinal, transaction in enumerate(statement, 1):
                data = transaction.data
                currency = str(data.get("currency") or "").upper()
                if not re.fullmatch(r"[A-Z]{3}", currency):
                    raise PaymentError("Wyciąg nie określa waluty. Wymagane jest saldo :60F: lub :60M:.")
                direction = data["status"]
                amount = abs(_money(str(data["amount"].amount)))
                if direction in ("D", "RC"):
                    amount = -amount
                value_date = data["date"].isoformat()
                booked_date = (data.get("entry_date") or data["date"]).isoformat()
                statement_dates.add(date.fromisoformat(booked_date))
                title = " ".join(str(data.get("transaction_details") or "").split())
                invoice_number = _extract_invoice_number(title)
                details = _description_details(str(data.get("transaction_details") or ""))
                bank_reference = str(data.get("bank_reference") or "").strip()
                reference = bank_reference or str(data.get("customer_reference") or "")
                if bank_reference and bank_reference.upper().replace(" ", "") not in {"NONREF", "NOTPROVIDED", "N/A", "UNKNOWN"}:
                    # Referencja banku identyfikuje operację także w eksportach
                    # o innych numerach wyciągu i kolejności wierszy.
                    identity = [bank_reference, value_date, booked_date, str(amount), currency, direction]
                else:
                    # Bez unikalnej referencji banku deduplikacja dotyczy tego
                    # samego wyciągu; identyczne rzeczywiste wpłaty zachowują osobne pozycje.
                    identity = [statement_id, sequence, ordinal,
                                str(data.get("transaction_reference") or ""), value_date, booked_date,
                                str(amount), currency, direction, reference]
                digest, legacy_hashes = _transaction_hashes(account, identity)
                result.append({
                    "ordinal": ordinal, "date": booked_date, "value_date": value_date,
                    "amount": amount, "currency": currency, "direction": direction,
                    "account": account, "reference": reference, "title": details["title"], "hash": digest,
                    "legacy_hashes": legacy_hashes,
                    "raw_title": title,
                    "operation": details["operation"],
                    "invoice_number": invoice_number, "contractor": details["contractor"],
                    "contractor_account": details["contractor_account"], "contractor_nip": details["contractor_nip"],
                })
        except PaymentError:
            raise
        except (ValueError, KeyError, TypeError, InvalidOperation, RuntimeError) as exc:
            raise PaymentError(f"Niepoprawny wyciąg MT940: {exc}") from exc
    if not result and not balance_only:
        raise PaymentError("Plik nie zawiera transakcji MT940 (:61:).")
    return result, accounts - {""}, statement_dates


def _record_bank_statement_import(conn, statement_dates):
    conn.execute("""
        WITH import_day AS (SELECT (clock_timestamp() AT TIME ZONE 'Europe/Warsaw')::date AS today)
        INSERT INTO app_settings(klucz, wartosc)
        SELECT %s, to_char(today, 'YYYY-MM-DD') FROM import_day
        UNION ALL
        SELECT %s, to_char(today, 'YYYY-MM-DD') FROM import_day WHERE today - 1 = ANY(%s::date[])
        ON CONFLICT(klucz) DO UPDATE SET wartosc = greatest(app_settings.wartosc, excluded.wartosc)
    """, (LAST_BANK_STATEMENT_IMPORT_DAY, PREVIOUS_DAY_STATEMENT_IMPORT_DAY, sorted(statement_dates)))


def payment_data_ready_on(conn, day: date) -> bool:
    """Check whether yesterday's bank data was entered or imported on the sending day."""
    midnight = datetime.combine(day, time.min, tzinfo=ZoneInfo('Europe/Warsaw'))
    # created_at stores a timestamp in the database session's time zone.
    return conn.execute("""
        SELECT EXISTS(SELECT 1 FROM app_settings WHERE klucz = %s AND wartosc = %s)
            OR EXISTS (
                SELECT 1 FROM faktury_platnosci p JOIN faktury i ON i.id = p.faktura_id
                WHERE p.manual_origin AND p.sposob = 'bank' AND i.kwota_brutto > 0
                  AND p.data_zaplaty = %s
                  AND p.created_at >= %s::timestamp AND p.created_at < %s::timestamp
            )
    """, (PREVIOUS_DAY_STATEMENT_IMPORT_DAY, day.isoformat(), day - timedelta(days=1),
          midnight, midnight + timedelta(days=1))).fetchone()[0]


@office_endpoint('app.db.dao_payments.import_mt940_file')
def import_mt940_file(path: str, actor_id: int, encoding: str | None = None) -> dict[str, int]:
    """Import outside credits from an ING statement with one PostgreSQL upsert."""
    if not _allowed(actor_id):
        raise PermissionError("Brak uprawnień do importu operacji bankowych.")
    source = Path(path)
    if source.stat().st_size > 20 * 1024 * 1024:
        raise PaymentError("Wyciąg przekracza 20 MB.")

    started = perf_counter()
    parsed, own_accounts, statement_dates = _parse_ing_mt940(source.read_bytes(), encoding)
    records_all = len(parsed)
    database_started = perf_counter()
    conn = get_conn()
    try:
        # Rachunki z nagłówków pozostają rozpoznawalne także przy wyciągach bez wpływów.
        if own_accounts:
            conn.execute("""
                INSERT INTO bank_statement_accounts(account)
                SELECT account FROM unnest(%s::text[]) AS header(account) ORDER BY account
                ON CONFLICT DO NOTHING
            """, (sorted(own_accounts),))
        candidate_accounts = {entry["contractor_account"] for entry in parsed} - own_accounts - {""}
        if candidate_accounts:
            # An ordered seek returns the first account at or after the candidate.
            # The equality check below removes misses without scanning rows for each miss.
            own_accounts.update(row[0] for row in conn.execute(f"""
                SELECT candidate.account
                FROM unnest(%s::text[]) AS candidate(account)
                LEFT JOIN bank_statement_accounts known ON known.account = candidate.account
                LEFT JOIN LATERAL (
                    SELECT {NORMALIZED_BANK_ACCOUNT} AS account
                    FROM bank_transakcje
                    WHERE {NORMALIZED_BANK_ACCOUNT} >= candidate.account
                    ORDER BY {NORMALIZED_BANK_ACCOUNT}
                    LIMIT 1
                ) found ON found.account = candidate.account
                WHERE known.account IS NOT NULL OR found.account IS NOT NULL
            """, (sorted(candidate_accounts),)))
        records = []
        own_count = 0
        for entry in parsed:
            contractor_account = entry["contractor_account"]
            operation = entry.get("operation", "") or entry["title"]
            if contractor_account in own_accounts or re.search(r"PRZELEW[\s-]+W[ŁL]ASNY\b", operation, re.IGNORECASE):
                own_count += 1
            elif entry["direction"] == "C" and entry["amount"] > 0:
                records.append(entry)

        if not records:
            _record_bank_statement_import(conn, statement_dates)
            conn.commit()
            return {"all": records_all, "new": 0, "duplicates": 0, "own": own_count}

        # PostgreSQL rejects an INSERT that affects the same conflict key twice.
        # MT940 files can repeat records, so retain the final representation for
        # each hash.  Duplicate reporting still uses the original record count.
        unique = {entry["hash"]: entry for entry in records}
        payload = json.dumps([
            {
                "hash": entry["hash"],
                "legacy_hashes": entry["legacy_hashes"],
                "rachunek": entry["account"],
                "data_operacji": str(entry["date"]),
                "data_waluty": str(entry["value_date"]),
                "kwota": str(entry["amount"]),
                "waluta": entry["currency"],
                "kierunek": entry["direction"],
                "kontrahent": entry.get("contractor", ""),
                "tytul": entry["title"],
                "referencja": entry["reference"],
                "kontrahent_nip": entry["contractor_nip"],
                "kontrahent_rachunek": entry["contractor_account"],
                "opis_surowy": entry["raw_title"],
            }
            for entry in unique.values()
        ], ensure_ascii=False)

        # ON CONFLICT takes the same row lock that the old SELECT FOR UPDATE
        # acquired.  The WHERE clause continues to protect transactions already
        # linked in faktury_platnosci.  xmax reports which returned rows were
        # newly inserted; updated rows and protected rows count as duplicates.
        inserted = conn.execute(
            """
            WITH incoming AS (
                SELECT *
                FROM jsonb_to_recordset(%s::jsonb) AS x(
                    hash text, legacy_hashes text[], rachunek text, data_operacji date, data_waluty date,
                    kwota numeric, waluta text, kierunek text, kontrahent text,
                    tytul text, referencja text, kontrahent_nip text,
                    kontrahent_rachunek text, opis_surowy text
                )
            ), upserted AS (
                INSERT INTO bank_transakcje
                  (hash, rachunek, data_operacji, data_waluty, kwota, waluta,
                   kierunek, kontrahent, tytul, referencja, kontrahent_nip,
                   kontrahent_rachunek, opis_surowy)
                SELECT COALESCE(legacy.hash, incoming.hash), rachunek, data_operacji, data_waluty, kwota, waluta,
                       kierunek, kontrahent, tytul, referencja, kontrahent_nip,
                       kontrahent_rachunek, opis_surowy
                FROM incoming
                LEFT JOIN LATERAL (
                    SELECT b.hash FROM bank_transakcje b
                    WHERE b.hash = incoming.hash OR b.hash = ANY(incoming.legacy_hashes)
                    ORDER BY (b.hash = incoming.hash) DESC, b.id
                    LIMIT 1
                ) legacy ON true
                ON CONFLICT(hash) DO UPDATE SET
                    kontrahent = EXCLUDED.kontrahent,
                    tytul = EXCLUDED.tytul,
                    kontrahent_nip = EXCLUDED.kontrahent_nip,
                    kontrahent_rachunek = EXCLUDED.kontrahent_rachunek,
                    opis_surowy = EXCLUDED.opis_surowy
                WHERE (bank_transakcje.kontrahent, bank_transakcje.tytul, bank_transakcje.kontrahent_nip,
                       bank_transakcje.kontrahent_rachunek, bank_transakcje.opis_surowy)
                      IS DISTINCT FROM (EXCLUDED.kontrahent, EXCLUDED.tytul, EXCLUDED.kontrahent_nip,
                                        EXCLUDED.kontrahent_rachunek, EXCLUDED.opis_surowy)
                  AND NOT EXISTS (
                    SELECT 1 FROM faktury_platnosci p
                    WHERE p.transakcja_id = bank_transakcje.id
                )
                RETURNING (xmax = 0) AS was_inserted
            )
            SELECT COUNT(*) FILTER (WHERE was_inserted) FROM upserted
            """,
            (payload,),
        ).fetchone()[0]
        _record_bank_statement_import(conn, statement_dates)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
        logger.info('mt940_import_postgres operations=%d read_parse_s=%.3f postgres_s=%.3f',
                    records_all, database_started - started, perf_counter() - database_started)

    inserted = int(inserted or 0)
    return {
        "all": records_all,
        "new": inserted,
        "duplicates": len(records) - inserted,
        "own": own_count,
    }


@office_endpoint('app.db.dao_payments.bank_import_summary')
def bank_import_summary(actor_id: int) -> dict:
    """Shared import inventory, independent of the importing employee."""
    if not _allowed(actor_id):
        raise PermissionError("Brak uprawnień do przeglądania wyciągów.")
    with get_conn() as conn:
        row = conn.execute("SELECT count(*) AS total FROM bank_transakcje").fetchone()
        scope = conn.execute("SELECT current_database() AS database, current_schema() AS schema").fetchone()
        return {"total": row["total"], "database": scope["database"], "schema": scope["schema"]}


def transfer_block_reason(transfer: dict) -> str:
    if transfer.get('own_transfer'):
        return 'Przelew między własnymi rachunkami.'
    if transfer.get('waluta', 'PLN') != 'PLN':
        return 'Operacja w innej walucie — rozliczanie dotyczy PLN.'
    if transfer.get('kierunek') not in (None, '', 'C', 'D'):
        return 'Storno — nie jest zwykłą wpłatą ani zwrotem.'
    amount = Decimal(str(transfer['kwota']))
    if amount == 0 or (amount > 0 and transfer.get('kierunek') == 'D') or (amount < 0 and transfer.get('kierunek') == 'C'):
        return 'Kwota i kierunek operacji nie odpowiadają wpłacie ani zwrotowi.'
    if Decimal(str(transfer['remaining'])) <= Decimal('0.009'):
        return 'Cała kwota przelewu jest już przypisana do rozliczeń.'
    return ''


@office_endpoint('app.db.dao_payments.bank_transfer_block_reason')
def bank_transfer_block_reason(transfer: dict) -> str:
    return transfer_block_reason(transfer)


_OWN_BANK_TRANSFER = f"""(
    b.kontrahent_rachunek IS NOT NULL AND b.kontrahent_rachunek <> '' AND (
        EXISTS (SELECT 1 FROM bank_statement_accounts known WHERE known.account = b.kontrahent_rachunek)
        OR EXISTS (SELECT 1 FROM bank_transakcje WHERE {NORMALIZED_BANK_ACCOUNT} = b.kontrahent_rachunek)
    )
)"""


@office_endpoint('app.db.dao_payments.list_unsettled_transfers')
def list_unsettled_transfers(actor_id: int, *, include_all: bool = False, limit: int = 1000) -> list[dict[str, Any]]:
    if not _allowed(actor_id):
        raise PermissionError("Brak uprawnień do przeglądania wyciągów.")
    if not isinstance(limit, int) or not 1 <= limit <= 1000000:
        raise PaymentError("Nieprawidłowy limit operacji.")
    conn = get_conn()
    try:
        conditions = "" if include_all else f"""WHERE {BANK_RECEIPTS}
            AND NOT {_OWN_BANK_TRANSFER} AND b.kwota - COALESCE(p.used, 0) > 0.009"""
        rows = conn.execute(
            f"""
            SELECT b.*, {_OWN_BANK_TRANSFER} AS own_transfer, ABS(b.kwota) - COALESCE(p.used, 0) AS remaining
            FROM bank_transakcje b
            LEFT JOIN LATERAL (
                SELECT SUM(kwota) AS used FROM faktury_platnosci WHERE transakcja_id=b.id
            ) p ON true
            {conditions}
            ORDER BY b.data_operacji DESC, b.id DESC
            LIMIT %s
            """, (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()

@office_endpoint('app.db.dao_payments.list_invoice_choices')
def list_invoice_choices(
    actor_id: int,
    *,
    offset: int = 0,
    references: list[str] | None = None,
    accounts: list[str] | None = None,
) -> list[dict[str, Any]]:

    if not _allowed(actor_id):
        raise PermissionError(
            "Brak uprawnień do rozliczania faktur."
        )

    if type(offset) is not int or offset < 0:
        raise PaymentError('Nieprawidłowa strona faktur.')
    if references is not None and accounts is not None:
        raise PaymentError('Wybierz wyszukiwanie po numerze faktury albo rachunku.')
    if references is not None:
        if (not isinstance(references, (list, tuple)) or len(references) > 1000
                or any(not isinstance(value, str) or len(value) > 240 for value in references)):
            raise PaymentError('Nieprawidłowe numery faktur.')
        references = sorted({_invoice_reference(value) for value in references} - {''})
        if not references:
            return []
        candidate_filter, params = f'AND {INVOICE_REFERENCE} = ANY(%s)', (references,)
    elif accounts is not None:
        if (not isinstance(accounts, (list, tuple)) or len(accounts) > 1000
                or any(not isinstance(value, str) or len(value) > 80 for value in accounts)):
            raise PaymentError('Nieprawidłowe numery rachunków.')
        accounts = sorted({_normalize_account(value) for value in accounts} - {''})
        if not accounts:
            return []
        candidate_filter = f'''AND firma_id IN (SELECT id FROM firmy
                                WHERE {NORMALIZED_COMPANY_BANK_ACCOUNT} = ANY(%s))'''
        params = (accounts,)
    else:
        candidate_filter, params = '', (INVOICE_CHOICE_PAGE_SIZE, offset)
    filtered = bool(candidate_filter)
    page = '' if filtered else 'LIMIT %s OFFSET %s'
    conn = get_conn()

    try:

        rows = conn.execute(
            f"""
            WITH RECURSIVE candidates AS (
                SELECT id, firma_id, kontrahent_id, numer, miesiac, kwota_brutto, rodzaj,
                       korygowana_faktura_id, nabywca_pelna, nabywca_nip, data_wystawienia, dokument_zrodlowy_id
                FROM faktury WHERE {BANK_INVOICE_ELIGIBLE} {candidate_filter}
            ), issued_finals AS (
                SELECT DISTINCT ON (i.dokument_zrodlowy_id) i.dokument_zrodlowy_id, i.id, i.kwota_brutto
                FROM faktury i JOIN candidates source ON source.id = i.dokument_zrodlowy_id
                WHERE source.rodzaj IN ('proforma', 'zaliczkowa') AND i.eksportowana = 1 AND i.cancelled_at IS NULL
                ORDER BY i.dokument_zrodlowy_id, i.id
            ), balances AS (
                SELECT faktura_id, SUM(kwota) AS paid,
                       SUM(kwota) FILTER (WHERE transakcja_id IS NULL AND sposob = 'bank') AS manual_unlinked,
                       jsonb_agg(jsonb_build_object('id', id, 'kwota', kwota, 'data_zaplaty', data_zaplaty) ORDER BY data_zaplaty, id)
                           FILTER (WHERE transakcja_id IS NULL AND sposob = 'bank') AS manual_payments
                FROM (
                    SELECT faktura_id, id, kwota, data_zaplaty, sposob, transakcja_id FROM faktury_platnosci
                    {"WHERE faktura_id IN (SELECT id FROM candidates UNION SELECT dokument_zrodlowy_id FROM candidates "
                     "UNION SELECT id FROM issued_finals)" if filtered else ""}
                    UNION ALL
                    SELECT source_correction_id, id, kwota, data_zaplaty, 'kompensata', NULL FROM faktury_platnosci
                    WHERE source_correction_id IS NOT NULL
                    {"AND source_correction_id IN (SELECT id FROM candidates)" if filtered else ""}
                ) all_payments GROUP BY faktura_id
            ), choices AS (
                SELECT i.id,i.firma_id,i.kontrahent_id,i.numer,i.miesiac,i.kwota_brutto,i.rodzaj,
                       i.korygowana_faktura_id,i.nabywca_pelna,i.nabywca_nip,i.data_wystawienia,
                       remaining.amount AS balance,
                       COALESCE(p.manual_payments, '[]'::jsonb) AS manual_payments
                FROM candidates i LEFT JOIN balances p ON p.faktura_id = i.id
                LEFT JOIN balances source ON source.faktura_id = i.dokument_zrodlowy_id
                LEFT JOIN issued_finals final ON final.dokument_zrodlowy_id = i.id
                LEFT JOIN balances final_payments ON final_payments.faktura_id = final.id
                CROSS JOIN LATERAL (
                    SELECT LEAST(
                        CASE WHEN i.rodzaj = 'korekta' THEN ABS(CAST(i.kwota_brutto AS NUMERIC(14,2)))
                             ELSE CAST(i.kwota_brutto AS NUMERIC(14,2)) END,
                        CAST(final.kwota_brutto AS NUMERIC(14,2)) - COALESCE(final_payments.paid, 0)
                    ) - COALESCE(p.paid, 0) - COALESCE(source.paid, 0) AS amount
                ) remaining
                WHERE remaining.amount > 0 OR COALESCE(p.manual_unlinked, 0) > 0
                ORDER BY i.data_wystawienia DESC NULLS LAST, i.id DESC {page}
            ), families(invoice_id, ancestor_id, parent_id, visited) AS (
                SELECT id,id,korygowana_faktura_id,ARRAY[id] FROM choices WHERE korygowana_faktura_id IS NOT NULL
                UNION ALL
                SELECT f.invoice_id,parent.id,parent.korygowana_faktura_id,f.visited || parent.id
                FROM families f JOIN faktury parent ON parent.id=f.parent_id
                WHERE parent.id <> ALL(f.visited)
            )
            SELECT i.id, i.firma_id, i.kontrahent_id, i.numer, i.miesiac, i.kwota_brutto,
                   CASE WHEN i.korygowana_faktura_id IS NULL THEN i.id ELSE family.ancestor_id END AS root_id,
                   COALESCE(NULLIF(TRIM(f.nazwa_skrocona), ''), f.nazwa, NULLIF(i.nabywca_pelna, ''), k.nazwa, '') AS buyer,
                   {company_label_sql('f')} AS buyer_label,
                   i.rodzaj, i.korygowana_faktura_id,
                   COALESCE(NULLIF(i.nabywca_nip, ''), f.nip, k.nip, '') AS nip,
                   COALESCE(f.nazwa, NULLIF(i.nabywca_pelna, ''), k.nazwa) AS buyer_full_name,
                   f.nazwa_skrocona AS buyer_short_name, i.nabywca_pelna AS buyer_invoice_name,
                   k.nazwa AS buyer_contractor_name,
                   f.konto_bankowe AS buyer_account,
                   i.balance, i.manual_payments
            FROM choices i
            LEFT JOIN families family ON family.invoice_id=i.id AND family.parent_id IS NULL
            LEFT JOIN firmy f ON f.id=i.firma_id
            LEFT JOIN kontrahenci k ON k.id=i.kontrahent_id
            ORDER BY i.data_wystawienia DESC NULLS LAST, i.id DESC
            """, params
        ).fetchall()

        # _allowed already requires finance-wide access; do not re-read the
        # employee's permissions for each invoice choice.
        return [dict(row) for row in rows]

    finally:
        conn.close()

def contractor_key(invoice: dict) -> tuple:
    if invoice.get("firma_id") is not None:
        return ("firma", invoice["firma_id"])
    if invoice.get("kontrahent_id") is not None:
        return ("kontrahent", invoice["kontrahent_id"])
    nip = re.sub(r"\D", "", str(invoice.get("nip") or ""))
    if len(nip) == 10:
        return ("nip", nip)
    name = _normalize_contractor_name(invoice.get("buyer") or "")
    return ("name", name) if name else ("invoice", invoice["id"])


@office_endpoint('app.db.dao_payments.invoice_contractor_key')
def invoice_contractor_key(invoice: dict) -> tuple:
    """Publiczny identyfikator nabywcy używany przez ręczny filtr płatności."""
    return contractor_key(invoice)


def _normalize_contractor_name(value) -> str:
    value = str(value or "").upper().replace("Ł", "L")
    value = "".join(c for c in unicodedata.normalize("NFKD", value) if not unicodedata.combining(c))
    value = " ".join(re.sub(r"[^A-Z0-9]", " ", value).split())
    value = value.replace("SPOLKA Z OGRANICZONA ODPOWIEDZIALNOSCIA", "SP Z O O").replace("SPOLKA JAWNA", "SP J")
    return value


def _name_tokens(name):
    stop = {"SP", "Z", "O", "J", "K", "SA", "S", "A", "I", "W", "ZOO", "SPOLKA"}
    return frozenset(token for token in name.split() if len(token) >= 2 and token not in stop)


def _contractor_name_matches(bank_name: str, invoice_name: str) -> bool:
    """Porównuje nazwę bez zależności od kolejności imienia i nazwiska.

    Bank może dopisać drugie imię albo dalszy fragment nazwy. Dopasowanie
    częściowe wymaga co najmniej dwóch pełnych członów, aby pojedyncze imię
    lub popularne słowo nie ograniczyło listy do niewłaściwej firmy.
    """
    bank_name = _normalize_contractor_name(bank_name)
    invoice_name = _normalize_contractor_name(invoice_name)
    if not bank_name or not invoice_name:
        return False
    if bank_name == invoice_name:
        return True
    bank_tokens = _name_tokens(bank_name)
    invoice_tokens = _name_tokens(invoice_name)
    if len(invoice_tokens) >= 2 and invoice_tokens.issubset(bank_tokens):
        return True
    # Bank często ucina nazwę, więc dopuszczamy też odwrotny kierunek.
    return len(bank_tokens) >= 2 and bank_tokens.issubset(invoice_tokens)


def _contractor_match_index(invoices: list[dict]) -> dict:
    """Buduje indeks raz dla całego odświeżenia, zamiast skanować faktury dla każdego przelewu."""
    grouped = {}
    by_number = {}
    by_nip = {}
    by_account = {}
    by_name = {}

    for invoice in invoices:
        key = contractor_key(invoice)
        grouped.setdefault(key, []).append(invoice)

        number = re.sub(r"[^A-Z0-9]", "", str(invoice.get("numer") or "").upper())
        if number:
            by_number.setdefault(number, set()).add(key)

        nip = re.sub(r"\D", "", str(invoice.get("nip") or ""))
        if len(nip) == 10:
            by_nip.setdefault(nip, set()).add(key)

        account = _normalize_account(invoice.get("buyer_account"))
        if account:
            by_account.setdefault(account, set()).add(key)

        for candidate in (
            invoice.get("buyer"),
            invoice.get("buyer_full_name"),
            invoice.get("buyer_short_name"),
            invoice.get("buyer_invoice_name"),
            invoice.get("buyer_contractor_name"),
        ):
            normalized = _normalize_contractor_name(candidate)
            if normalized:
                by_name.setdefault(normalized, set()).add(key)

    by_tokens, by_token, by_anchor = {}, {}, {}
    for name, keys in by_name.items():
        tokens = _name_tokens(name)
        if len(tokens) >= 2:
            by_tokens.setdefault(tokens, set()).update(keys)
    for tokens in by_tokens:
        for token in tokens:
            by_token.setdefault(token, set()).add(tokens)
    for tokens in by_tokens:
        anchor = min(tokens, key=lambda token: (len(by_token[token]), token))
        by_anchor.setdefault(anchor, set()).add(tokens)

    return {
        "grouped": grouped,
        "by_number": by_number,
        "by_nip": by_nip,
        "by_account": by_account,
        "by_name": by_name,
        "by_tokens": by_tokens,
        "by_token": by_token,
        "by_anchor": by_anchor,
    }


def _indexed_name_keys(name, index):
    keys = set(index["by_name"].get(name, ()))
    tokens = _name_tokens(name)
    if len(tokens) < 2:
        return keys
    # A longer invoice name contains every bank token. A shorter name must
    # share its rarest token with the bank, even when word order changes.
    postings = [index["by_token"].get(token, ()) for token in tokens]
    for candidate in min(postings, key=len):
        if tokens <= candidate:
            keys.update(index["by_tokens"][candidate])
    for token in tokens:
        for candidate in index["by_anchor"].get(token, ()):
            if candidate < tokens:
                keys.update(index["by_tokens"][candidate])
    return keys


def _resolved_contractor(keys, grouped, unresolved, reason):
    if len(keys) != 1:
        return dict(unresolved, reason="Dane wskazują kilku kontrahentów; sprawdź fakturę ręcznie.")
    key = next(iter(keys))
    return {
        "company_key": key,
        "resolved_contractor": grouped[key][0].get("buyer") or "Kontrahent",
        "confident": True,
        "reason": reason,
    }


@office_endpoint('app.db.dao_payments.match_invoice_contractor')
def match_invoice_contractor(transaction: dict, invoices: list[dict]) -> dict:
    """Rozpoznaje jednego nabywcę; nigdy nie zatwierdza zapłaty ani faktury."""
    unresolved = {"company_key": None, "resolved_contractor": None, "confident": False,
                  "reason": "Nie rozpoznano jednoznacznie kontrahenta; wybierz fakturę ręcznie."}
    if not invoices:
        return unresolved
    grouped = {}
    for invoice in invoices:
        grouped.setdefault(contractor_key(invoice), []).append(invoice)
    raw = str(transaction.get("opis_surowy") or transaction.get("raw_title") or transaction.get("tytul") or transaction.get("title") or "")
    text = raw + " " + str(transaction.get("tytul") or transaction.get("title") or "")
    numbers = _numbered_references(text)
    invoice_keys = {contractor_key(inv) for inv in invoices if numbers and re.sub(
        r"[^A-Z0-9]", "", str(inv.get("numer") or "").upper()) in numbers}
    details = _description_details(raw)
    nip = re.sub(r"\D", "", str(transaction.get("kontrahent_nip") or transaction.get("contractor_nip") or details["contractor_nip"]))
    nip_keys = {contractor_key(inv) for inv in invoices if len(nip) == 10 and re.sub(r"\D", "", str(inv.get("nip") or "")) == nip}

    def resolved(keys, reason):
        if len(keys) != 1:
            return dict(unresolved, reason="Dane wskazują kilku kontrahentów; sprawdź fakturę ręcznie.")
        key = next(iter(keys))
        return {"company_key": key, "resolved_contractor": grouped[key][0].get("buyer") or "Kontrahent",
                "confident": True, "reason": reason}

    if invoice_keys:
        if len(invoice_keys) != 1:
            return resolved(invoice_keys, "")
        if len(nip) == 10 and (not nip_keys or not invoice_keys.issubset(nip_keys)):
            return dict(unresolved, reason="Numer faktury i NIP wskazują różnych kontrahentów; sprawdź ręcznie.")
        return resolved(invoice_keys, "Dopasowano nabywcę po numerze faktury w tytule przelewu.")
    if len(nip) == 10:
        return resolved(nip_keys, "Dopasowano kontrahenta po NIP.") if nip_keys else unresolved
    account = _normalize_account(transaction.get("kontrahent_rachunek") or transaction.get("contractor_account") or details["contractor_account"])
    account_keys = {contractor_key(inv) for inv in invoices if account and _normalize_account(inv.get("buyer_account")) == account}
    if account_keys:
        return resolved(account_keys, "Dopasowano kontrahenta po rachunku nadawcy.")
    name = _normalize_contractor_name(transaction.get("kontrahent") or transaction.get("contractor") or details["contractor"])
    name_keys = {contractor_key(inv) for inv in invoices if name and any(
        _contractor_name_matches(name, candidate)
        for candidate in (inv.get("buyer"), inv.get("buyer_full_name"), inv.get("buyer_short_name"),
                          inv.get("buyer_invoice_name"), inv.get("buyer_contractor_name"))
    )}
    return resolved(name_keys, "Dopasowano kontrahenta po nazwie nadawcy.") if name_keys else unresolved


def match_invoice_contractors(transactions: list[dict], invoices: list[dict]) -> dict[int, dict]:
    """Rozpoznaje kontrahentów dla całej listy przy użyciu jednego wspólnego indeksu."""
    index = _contractor_match_index(invoices)
    grouped = index["grouped"]
    unresolved = {
        "company_key": None,
        "resolved_contractor": None,
        "confident": False,
        "reason": "Nie rozpoznano jednoznacznie kontrahenta; wybierz fakturę ręcznie.",
    }
    results = {}

    for transaction in transactions:
        raw = str(
            transaction.get("opis_surowy")
            or transaction.get("raw_title")
            or transaction.get("tytul")
            or transaction.get("title")
            or ""
        )
        text = raw + " " + str(transaction.get("tytul") or transaction.get("title") or "")
        numbers = _numbered_references(text)
        number_keys = set()
        for number in numbers:
            number_keys.update(index["by_number"].get(number, ()))

        details = _description_details(raw)
        nip = re.sub(
            r"\D",
            "",
            str(
                transaction.get("kontrahent_nip")
                or transaction.get("contractor_nip")
                or details["contractor_nip"]
            ),
        )
        nip_keys = set(index["by_nip"].get(nip, ())) if len(nip) == 10 else set()

        if number_keys:
            if len(number_keys) == 1 and len(nip) == 10 and (
                not nip_keys or not number_keys.issubset(nip_keys)
            ):
                match = dict(
                    unresolved,
                    reason="Numer faktury i NIP wskazują różnych kontrahentów; sprawdź ręcznie.",
                )
            else:
                match = _resolved_contractor(
                    number_keys,
                    grouped,
                    unresolved,
                    "Dopasowano nabywcę po numerze faktury w tytule przelewu.",
                )
        elif len(nip) == 10:
            match = (
                _resolved_contractor(nip_keys, grouped, unresolved, "Dopasowano kontrahenta po NIP.")
                if nip_keys else unresolved
            )
        else:
            account = _normalize_account(
                transaction.get("kontrahent_rachunek")
                or transaction.get("contractor_account")
                or details["contractor_account"]
            )
            account_keys = set(index["by_account"].get(account, ())) if account else set()
            if account_keys:
                match = _resolved_contractor(
                    account_keys, grouped, unresolved, "Dopasowano kontrahenta po rachunku nadawcy."
                )
            else:
                name = _normalize_contractor_name(
                    transaction.get("kontrahent")
                    or transaction.get("contractor")
                    or details["contractor"]
                )
                name_keys = _indexed_name_keys(name, index)
                match = (
                    _resolved_contractor(
                        name_keys, grouped, unresolved, "Dopasowano kontrahenta po nazwie nadawcy."
                    )
                    if name_keys
                    else unresolved
                )

        results[int(transaction["id"])] = match

    return results


@office_endpoint('app.db.dao_payments.invoice_choices_for_transaction')
def invoice_choices_for_transaction(transaction: dict, invoices: list[dict]) -> list[dict]:
    match = match_invoice_contractor(transaction, invoices)
    return [inv for inv in invoices if contractor_key(inv) == match["company_key"]] if match["confident"] else list(invoices)


class InvoiceSuggestionIndex:
    """Index the possible suggestions once, then apply the original ranking."""

    def __init__(self, invoices):
        self.invoices = {}
        self.by_reference = {}
        self.by_prefix = {}
        self.by_nip_and_amount = {}
        for invoice in invoices:
            invoice_id = int(invoice["id"])
            number = re.sub(r"\s+", "", str(invoice.get("numer") or "")).casefold()
            normalized = re.sub(r"[^A-Z0-9]", "", number.upper())
            nip = re.sub(r"\D", "", str(invoice.get("nip") or ""))
            balance = _money(str(invoice["balance"]))
            self.invoices[invoice_id] = (number, normalized, nip, balance)
            if len(number) >= 5:
                if normalized:
                    self.by_reference.setdefault(normalized, set()).add(invoice_id)
                prefix = number[:10]
                self.by_prefix.setdefault(len(prefix), {}).setdefault(prefix, set()).add(invoice_id)
            if len(nip) == 10:
                self.by_nip_and_amount.setdefault((nip, balance), set()).add(invoice_id)

    def rank(self, transaction, allowed=None):
        title = re.sub(r"\s+", "", str(transaction.get("tytul") or "")).casefold()
        numeric_title = re.sub(r"\D", "", title)
        amount = _money(str(transaction.get("remaining") or transaction.get("kwota") or 0))
        references = _numbered_references(str(transaction.get("opis_surowy") or ""))
        if reference := _invoice_reference(_extract_invoice_number(title)):
            references.add(reference)
        candidates = set()
        for reference in references:
            candidates.update(self.by_reference.get(reference, ()))
        for length, prefixes in self.by_prefix.items():
            for offset in range(len(title) - length + 1):
                candidates.update(prefixes.get(title[offset:offset + length], ()))
        for offset in range(len(numeric_title) - 9):
            candidates.update(self.by_nip_and_amount.get((numeric_title[offset:offset + 10], amount), ()))
        if allowed is not None:
            candidates.intersection_update(allowed)
        results = []
        for invoice_id in candidates:
            number, normalized, nip, balance = self.invoices[invoice_id]
            invoice_in_title = len(number) >= 5 and (number in title or normalized in references)
            nip_in_title = len(nip) == 10 and nip in numeric_title
            if invoice_in_title and balance == amount:
                score = 0 if nip_in_title else 1
            elif invoice_in_title:
                score = 2
            elif nip_in_title and balance == amount:
                score = 3
            else:
                continue
            results.append((score, invoice_id))
        return [invoice_id for _, invoice_id in sorted(results)]


def suggest_invoice_ids(transaction: dict[str, Any], invoices: list[dict[str, Any]]) -> list[int]:
    """Rank suggestions for a single transfer. Confirmation is always manual."""
    return InvoiceSuggestionIndex(invoices).rank(transaction)


@office_endpoint('app.db.dao_payments.suggested_invoice_ids')
def suggested_invoice_ids(transaction: dict[str, Any], invoices: list[dict[str, Any]]) -> list[int]:
    return suggest_invoice_ids(transaction, invoices)


@office_endpoint('app.db.dao_payments.apply_invoice_correction')
def apply_invoice_correction(correction_id, invoice_id, amount, paid_on, actor_id):
    """Apply an issued negative correction as credit, without inventing cash."""
    if not _allowed(actor_id):
        raise PermissionError('Brak uprawnień do rozliczania korekt.')
    amount, when = _money(str(amount)), _check_date(paid_on)
    if amount <= 0 or correction_id == invoice_id:
        raise PaymentError('Wybierz korektę, fakturę i dodatnią kwotę rozliczenia.')
    conn = get_conn()
    try:
        rows = conn.execute('SELECT * FROM faktury WHERE id = ANY(%s) ORDER BY id FOR UPDATE',
                            (sorted({correction_id, invoice_id}),)).fetchall()
        by_id = {row['id']: row for row in rows}
        credit, debit = by_id.get(correction_id), by_id.get(invoice_id)
        if not credit or not debit or any(not can_access_invoice(actor_id, row['firma_id']) for row in rows):
            raise PaymentError('Nie znaleziono dostępnej korekty lub faktury.')
        if any(not row['eksportowana'] or row['cancelled_at'] for row in rows):
            raise PaymentError('Rozliczać można tylko wystawione i nieanulowane dokumenty.')
        if credit['rodzaj'] != 'korekta' or Decimal(str(credit['kwota_brutto'])) >= 0 or Decimal(str(debit['kwota_brutto'])) <= 0:
            raise PaymentError('Rozliczenie wymaga korekty ujemnej i dodatniej należności.')
        def root(row):
            seen = set()
            while row['korygowana_faktura_id'] is not None:
                if row['id'] in seen:
                    raise PaymentError('Nieprawidłowy łańcuch korekt.')
                seen.add(row['id'])
                row = conn.execute('SELECT * FROM faktury WHERE id = %s', (row['korygowana_faktura_id'],)).fetchone()
                if row is None:
                    raise PaymentError('Brak faktury źródłowej korekty.')
            return row['id']
        def contractor(row):
            return contractor_key({**dict(row), 'nip': row['nabywca_nip'], 'buyer': row['nabywca_pelna']})
        if contractor(credit) != contractor(debit) or root(credit) != root(debit):
            raise PaymentError('Korekta musi dotyczyć tej samej faktury źródłowej i kontrahenta.')
        if amount > _remaining_payment_balance(conn, credit):
            raise PaymentError('Kwota przekracza niewykorzystane saldo korekty.')
        if amount > _remaining_payment_balance(conn, debit):
            raise PaymentError('Kwota przekracza pozostałą należność faktury.')
        conn.execute("INSERT INTO faktury_platnosci(faktura_id, source_correction_id, data_zaplaty, kwota, sposob, pracownik_id) "
                     "VALUES (%s,%s,%s,%s,'kompensata',%s)", (invoice_id, correction_id, when, amount, actor_id))
        create_draft_after_payment(conn, invoice_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _check_date(value: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except (ValueError, TypeError) as exc:
        raise PaymentError("Podaj datę w formacie RRRR-MM-DD.") from exc


@office_endpoint('app.db.dao_payments.get_invoice_payment_summary')
def get_invoice_payment_summary(invoice_id: int, actor_id: int) -> dict[str, Any]:
    if not _allowed(actor_id):
        raise PermissionError("Brak uprawnień do przeglądania rozliczeń.")
    conn = get_conn()
    try:
        invoice = conn.execute("SELECT * FROM faktury WHERE id = %s", (invoice_id,)).fetchone()
        if not invoice or not can_access_invoice(actor_id, invoice["firma_id"]):
            raise PaymentError("Nie znaleziono dostępnej faktury.")
        if invoice["rodzaj"] not in PAYABLE_KINDS or not invoice["eksportowana"]:
            raise PaymentError("Rozliczać można tylko wystawione faktury.")
        payments = [dict(row) for row in conn.execute(
            "SELECT * FROM faktury_platnosci WHERE faktura_id IN (%s, %s) OR source_correction_id = %s "
            "ORDER BY data_zaplaty, id",
            (invoice_id, invoice['dokument_zrodlowy_id'], invoice_id),
        ).fetchall()]
        total = _money(str(invoice["kwota_brutto"]))
        paid = sum((row["kwota"] for row in payments), Decimal("0.00"))
        last_date = max((row["data_zaplaty"] for row in payments), default=None)
        payable = invoice_payment_total(invoice)
        balance = _remaining_payment_balance(conn, invoice, paid=paid)
        return {"total": total, "paid": paid, "balance": balance, "payments": payments,
                "paid_on": last_date.isoformat() if last_date and payable > 0 and paid >= payable else None}
    finally:
        conn.close()


@office_endpoint('app.db.dao_payments.monthly_invoice_payments')
def monthly_invoice_payments(month: str, firm_ids: list[int] | None = None) -> dict[int, list[dict[str, Any]]]:
    """Faktury wystawione za miesiąc z historią wpłat, opcjonalnie dla wybranych firm."""
    if firm_ids is not None and not firm_ids:
        return {}
    scope = "AND i.firma_id = ANY(%s)" if firm_ids is not None else ""
    params = (month, firm_ids) if firm_ids is not None else (month,)
    conn = get_conn()
    try:
        rows = conn.execute(f"""
            SELECT i.id, i.firma_id, i.numer, i.kwota_brutto, i.rodzaj, i.ksef_paid_in_full,
                   p.id AS payment_id, p.kwota, p.data_zaplaty, p.sposob
            FROM faktury i LEFT JOIN faktury_platnosci p ON {INVOICE_PAYMENT_MATCH}
            WHERE i.miesiac = %s AND i.rodzaj IN ('faktura', 'zaliczkowa', 'proforma')
              AND COALESCE(i.eksportowana, 0) = 1 AND i.cancelled_at IS NULL AND i.firma_id IS NOT NULL
              {scope}
            ORDER BY i.id, p.data_zaplaty, p.id
        """, params).fetchall()
        source_ids = sorted({row['id'] for row in rows if row['rodzaj'] in PAYMENT_TRIGGER_KINDS})
        final_balances = _final_balances_by_source(conn, source_ids)
        invoices = {}
        for row in rows:
            invoice = invoices.setdefault(row["id"], {
                "id": row["id"], "firma_id": row["firma_id"], "numer": row["numer"] or "—",
                "ksef_paid_in_full": bool(row["ksef_paid_in_full"] and row["rodzaj"] in ("faktura", "zaliczkowa")),
                "total": _money(str(row["kwota_brutto"])), "payments": [],
            })
            if row["payment_id"] is not None:
                invoice["payments"].append({"kwota": row["kwota"], "data_zaplaty": row["data_zaplaty"], "sposob": row["sposob"]})
        companies = {}
        for invoice in invoices.values():
            paid = sum((p["kwota"] for p in invoice["payments"]), Decimal("0.00"))
            last_date = max((p["data_zaplaty"] for p in invoice["payments"]), default=None)
            invoice["paid"] = paid
            invoice["balance"] = min(invoice["total"], final_balances.get(invoice["id"], invoice["total"])) - paid
            if invoice["ksef_paid_in_full"]:
                invoice["balance"] = Decimal("0.00")
            invoice["paid_on"] = last_date if last_date and invoice["total"] > 0 and paid >= invoice["total"] else None
            companies.setdefault(invoice["firma_id"], []).append(invoice)
        return companies
    finally:
        conn.close()


@office_endpoint('app.db.dao_payments.confirm_bank_payment')
def confirm_bank_payment(transaction_id: int, invoice_id: int, amount: Any, actor_id: int,
                         *, manual_payment_id=None, allow_legacy_credit=False) -> None:
    if not _allowed(actor_id):
        raise PermissionError("Brak uprawnień do rozliczania faktur.")
    amount = _money(str(amount))
    if amount <= 0:
        raise PaymentError("Kwota rozliczenia musi być dodatnia.")
    conn = get_conn()
    try:
        transfer = conn.execute(
            f"SELECT b.*, {_OWN_BANK_TRANSFER} AS own_transfer FROM bank_transakcje b WHERE b.id = %s FOR UPDATE OF b",
            (transaction_id,),
        ).fetchone()
        invoice = conn.execute("SELECT * FROM faktury WHERE id = %s FOR UPDATE", (invoice_id,)).fetchone()
        if not transfer or not invoice:
            raise PaymentError("Nie znaleziono operacji bankowej lub faktury.")
        if not can_access_invoice(actor_id, invoice["firma_id"]):
            raise PermissionError("Brak dostępu do wskazanej faktury.")
        if transfer["own_transfer"]:
            raise PaymentError("Przelew między własnymi rachunkami nie może rozliczyć faktury.")
        if transfer["waluta"] != "PLN":
            raise PaymentError("Do faktury w PLN można przypisać wyłącznie przelew w PLN.")
        if transfer['kierunek'] in (None, '') and not allow_legacy_credit:
            raise PaymentError('Starszy import nie zawiera kierunku operacji. Potwierdź, że jest to zwykły wpływ.')
        refund = invoice['rodzaj'] == 'korekta' and Decimal(str(invoice['kwota_brutto'])) < 0
        if transfer["kierunek"] not in (('D', None, '') if refund else ('C', None, '')):
            raise PaymentError('Wpływ przypisz do należności, a wypływ do zwrotu na korekcie ujemnej. Storna są wyłączone.')
        if invoice["cancelled_at"]:
            raise PaymentError("Faktura jest anulowana.")
        if ((transfer['kwota'] >= 0 if refund else transfer['kwota'] <= 0)
                or invoice["rodzaj"] not in PAYABLE_KINDS or not invoice["eksportowana"]):
            raise PaymentError('Kierunek przelewu nie odpowiada należności lub zwrotowi na wystawionej fakturze.')
        already_transfer = conn.execute(
            "SELECT COALESCE(SUM(kwota), 0) FROM faktury_platnosci WHERE transakcja_id = %s",
            (transaction_id,),
        ).fetchone()[0]
        if amount > abs(transfer["kwota"]) - already_transfer + Decimal("0.009"):
            raise PaymentError("Kwota przekracza niewykorzystaną wartość przelewu.")
        if manual_payment_id is not None:
            manual = conn.execute('SELECT * FROM faktury_platnosci WHERE id = %s FOR UPDATE', (manual_payment_id,)).fetchone()
            if (not manual or manual['faktura_id'] != invoice_id or manual['sposob'] != 'bank'
                    or manual['transakcja_id'] is not None):
                raise PaymentError('Ręczna wpłata jest już powiązana lub nie dotyczy tej faktury. Odśwież listę.')
            if amount > manual['kwota']:
                raise PaymentError('Kwota przekracza niepowiązaną ręczną wpłatę.')
            if amount == manual['kwota']:
                conn.execute('UPDATE faktury_platnosci SET transakcja_id = %s, manual_origin = true, '
                             'bank_linked_by = %s, bank_linked_at = clock_timestamp() WHERE id = %s',
                             (transaction_id, actor_id, manual_payment_id))
            else:
                conn.execute('UPDATE faktury_platnosci SET kwota = kwota - %s, manual_origin = true WHERE id = %s',
                             (amount, manual_payment_id))
                conn.execute("""
                    INSERT INTO faktury_platnosci(faktura_id, transakcja_id, data_zaplaty, kwota, sposob,
                        pracownik_id, manual_origin, bank_linked_by, bank_linked_at, created_at)
                    VALUES (%s,%s,%s,%s,'bank',%s,true,%s,clock_timestamp(),%s)
                """, (invoice_id, transaction_id, manual['data_zaplaty'], amount, manual['pracownik_id'],
                      actor_id, manual['created_at']))
            conn.commit()
            return
        if amount > _remaining_payment_balance(conn, invoice) + Decimal("0.009"):
            raise PaymentError("Kwota przekracza nierozliczone saldo faktury.")
        conn.execute(
            """
            INSERT INTO faktury_platnosci
              (faktura_id, transakcja_id, data_zaplaty, kwota, sposob, pracownik_id)
            VALUES (%s, %s, %s, %s, 'bank', %s)
            """,
            (invoice_id, transaction_id, transfer["data_operacji"], amount, actor_id),
        )
        create_draft_after_payment(conn, invoice_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@office_endpoint('app.db.dao_payments.record_cash_payment')
def record_cash_payment(invoice_id: int, paid_on: str, amount: Any, actor_id: int) -> None:
    _record_unlinked_payment(invoice_id, paid_on, amount, actor_id, "gotowka")


@office_endpoint('app.db.dao_payments.record_manual_payment')
def record_manual_payment(invoice_id: int, paid_on: str, amount: Any, actor_id: int) -> None:
    """Bank payment confirmed manually, without requiring an MT940 transaction."""
    _record_unlinked_payment(invoice_id, paid_on, amount, actor_id, "bank")


def _record_unlinked_payment(invoice_id, paid_on, amount, actor_id, method):
    if not _allowed(actor_id):
        raise PermissionError("Brak uprawnień do oznaczenia płatności.")
    when = _check_date(paid_on)
    payment = _money(str(amount))
    if payment <= 0:
        raise PaymentError("Kwota musi być dodatnia.")
    conn = get_conn()
    try:
        inv = conn.execute("SELECT * FROM faktury WHERE id = %s FOR UPDATE", (invoice_id,)).fetchone()
        if not inv or inv["rodzaj"] not in PAYABLE_KINDS or not can_access_invoice(actor_id, inv["firma_id"]):
            raise PaymentError("Nie znaleziono dostępnej faktury.")
        if inv["cancelled_at"]:
            raise PaymentError("Faktura jest anulowana.")
        if not inv["eksportowana"]:
            raise PaymentError("Rozliczać można tylko wystawione faktury.")
        if payment > _remaining_payment_balance(conn, inv) + Decimal("0.009"):
            raise PaymentError("Kwota przekracza pozostałe saldo faktury.")
        conn.execute(
            """
            INSERT INTO faktury_platnosci
              (faktura_id, data_zaplaty, kwota, sposob, pracownik_id, manual_origin)
            VALUES (%s, %s, %s, %s, %s, %s)
            """, (invoice_id, when, payment, method, actor_id, method == 'bank'),
        )
        create_draft_after_payment(conn, invoice_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
@office_endpoint('app.db.dao_payments.list_company_choices')
def list_company_choices(actor_id: int) -> list[dict[str, Any]]:
    """Wszystkie dostępne firmy, także te bez otwartych faktur (do ręcznego wyboru)."""
    if not _allowed(actor_id):
        raise PermissionError("Brak uprawnień do rozliczania faktur.")
    conn = get_conn()
    try:
        rows = conn.execute(
            f"SELECT 'firma' AS kind, f.id, COALESCE({company_label_sql('f')}, '') AS buyer, f.nip FROM firmy f "
            "UNION ALL SELECT 'kontrahent', id, COALESCE(nazwa, ''), nip FROM kontrahenci "
            "ORDER BY 3"
        ).fetchall()
        return [dict(row) for row in rows if row['buyer']]
    finally:
        conn.close()


@office_endpoint('app.db.dao_payments.payments_for_invoices')
def payments_for_invoices(invoice_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """Wpłaty przypisane do podanych faktur (do kolumny i podpowiedzi na liście faktur)."""
    if not invoice_ids:
        return {}
    conn = get_conn()
    try:
        rows = conn.execute(
            f"""
            SELECT i.id AS invoice_id, p.id, p.faktura_id, p.source_correction_id, p.data_zaplaty, p.kwota, p.sposob
            FROM faktury i
            JOIN faktury_platnosci p ON {INVOICE_PAYMENT_MATCH} OR p.source_correction_id = i.id
            WHERE i.id = ANY(%s) ORDER BY p.data_zaplaty, p.id
            """, (sorted({int(i) for i in invoice_ids}),),
        ).fetchall()
        result: dict[int, list[dict[str, Any]]] = {}
        for row in rows:
            payment = dict(row)
            result.setdefault(payment.pop('invoice_id'), []).append(payment)
        return result
    finally:
        conn.close()


@office_endpoint('app.db.dao_payments.list_settlements')
def list_settlements(
    actor_id: int, firma_id: int | None = None, search: str = "", limit: int = 500, *, kontrahent_id: int | None = None,
) -> list[dict[str, Any]]:
    """Rozliczenia faktur (od najnowszych) z danymi faktury i przelewu."""
    if not _allowed(actor_id):
        raise PermissionError("Brak uprawnień do przeglądania rozliczeń.")
    # Dostęp do faktur obowiązuje dla całej zakładki, także dla kontrahentów bez firmy.
    if not can_access_invoice(actor_id, None):
        return []
    conn = get_conn()
    try:
        params: list[Any] = []
        where = ""
        if firma_id is not None:
            where += " AND i.firma_id = %s"
            params.append(firma_id)
        if kontrahent_id is not None:
            where += " AND i.kontrahent_id = %s"
            params.append(kontrahent_id)
        name = f"COALESCE({company_label_sql('f')}, i.nabywca_pelna, '')"
        if search.strip():
            where += (f" AND (i.numer ILIKE %s OR {name} ILIKE %s"
                      " OR COALESCE(b.tytul, '') ILIKE %s OR COALESCE(b.kontrahent, '') ILIKE %s)")
            params += [f"%{search.strip()}%"] * 4
        rows = conn.execute(
            f"""
            SELECT p.id, p.faktura_id, p.data_zaplaty, p.kwota, p.sposob, p.created_at, p.transakcja_id, p.manual_origin,
                   i.numer, i.data_wystawienia, i.firma_id, i.kwota_brutto, correction.numer AS correction_number,
                   {name} AS buyer,
                   b.kontrahent AS bank_sender, b.tytul AS bank_title,
                   TRIM(COALESCE(w.imie, '') || ' ' || COALESCE(w.nazwisko, '')) AS actor_name
            FROM faktury_platnosci p
            JOIN faktury i ON i.id = p.faktura_id
            LEFT JOIN faktury correction ON correction.id = p.source_correction_id
            LEFT JOIN firmy f ON f.id = i.firma_id
            LEFT JOIN bank_transakcje b ON b.id = p.transakcja_id
            LEFT JOIN pracownicy w ON w.id = p.pracownik_id
            WHERE 1 = 1 {where}
            ORDER BY p.data_zaplaty DESC, p.id DESC LIMIT %s
            """, (*params, index(limit)),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


@office_endpoint('app.db.dao_payments.revert_settlement')
def revert_settlement(payment_id: int, actor_id: int) -> None:
    """Wycofuje wpłatę albo samo powiązanie ręcznej wpłaty z wyciągiem."""
    if not _allowed(actor_id):
        raise PermissionError("Brak uprawnień do wycofania rozliczenia.")
    conn = get_conn()
    try:
        source = conn.execute(
            """SELECT f.firma_id FROM faktury f JOIN faktury_platnosci p ON p.faktura_id = f.id
               WHERE p.id = %s FOR UPDATE OF f""", (payment_id,),
        ).fetchone()
        payment = conn.execute("SELECT * FROM faktury_platnosci WHERE id = %s FOR UPDATE", (payment_id,)).fetchone()
        if not payment:
            raise PaymentError("Rozliczenie już nie istnieje. Odśwież listę.")
        if not source or not can_access_invoice(actor_id, source["firma_id"]):
            raise PermissionError("Brak dostępu do wskazanej faktury.")
        if payment['manual_origin'] and payment['transakcja_id'] is not None:
            conn.execute('UPDATE faktury_platnosci SET transakcja_id = NULL, bank_linked_by = NULL, bank_linked_at = NULL WHERE id = %s',
                         (payment_id,))
        else:
            conn.execute("DELETE FROM faktury_platnosci WHERE id = %s", (payment_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@office_endpoint('app.db.dao_payments.delete_bank_transaction')
def delete_bank_transaction(
    transaction_id: int,
    actor_id: int,
    *, preserve_payments: bool = False,
) -> None:

    if not _allowed(actor_id):
        raise PermissionError(
            "Brak uprawnień."
        )

    conn = get_conn()

    try:
        if not conn.execute("SELECT id FROM bank_transakcje WHERE id = %s FOR UPDATE", (transaction_id,)).fetchone():
            raise PaymentError("Nie znaleziono przelewu.")

        payment = conn.execute(
            """
            SELECT manual_origin
            FROM faktury_platnosci
            WHERE transakcja_id = %s
            ORDER BY id FOR UPDATE
            """,
            (transaction_id,),
        ).fetchall()

        if not preserve_payments and any(not row['manual_origin'] for row in payment):
            raise PaymentError(
                "Przelew jest już użyty w rozliczeniu faktury."
            )

        conn.execute('UPDATE faktury_platnosci SET transakcja_id = NULL, manual_origin = true, bank_linked_by = NULL, bank_linked_at = NULL '
                     'WHERE transakcja_id = %s', (transaction_id,))

        row = conn.execute(
            """
            DELETE FROM bank_transakcje
            WHERE id = %s
            RETURNING id
            """,
            (transaction_id,),
        ).fetchone()

        if not row:
            raise PaymentError(
                "Nie znaleziono przelewu."
            )

        conn.commit()

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()
