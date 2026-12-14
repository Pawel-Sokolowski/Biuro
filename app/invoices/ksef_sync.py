"""Synchronizacja numerów KSeF z wystawionymi fakturami (backend, bez UI)."""

from __future__ import annotations
from app.remote.boundary import endpoint as office_endpoint

import logging
import base64
import hashlib
import json
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Optional
from psycopg.types.json import Jsonb

from app.db.dao_app_settings import get_setting, set_setting
from app.db.dao_conn import get_conn
from app.db.dao_invoices import _reserve_number, link_imported_corrections, list_issued_without_ksef, set_invoice_number, set_ksef_number
from app.invoices.ksef_client import ENVIRONMENTS, KsefClient, KsefError
from app.utils.crypto import decrypt_password, encrypt_password
from app.utils.parsing import normalize_identifier as _digits

logger = logging.getLogger(__name__)

NIP_KEY = "ksef_nip"
TOKEN_KEY = "ksef_token_enc"
ENV_KEY = "ksef_srodowisko"
# API ogranicza zakres dat pojedynczego zapytania
WINDOW_DAYS = 90
BATCH_EXPORT_THRESHOLD = 10
INVOICE_KINDS = {
    "VAT": "faktura",
    "ZAL": "zaliczkowa",
    "KOR": "korekta",
    "KOR_ZAL": "korekta",
    "KOR_ROZ": "korekta",
}
PAYMENT_METHODS = {
    "1": "Gotówka",
    "2": "Karta",
    "3": "Bon",
    "4": "Czek",
    "5": "Kredyt",
    "6": "Przelew",
    "7": "Mobilna",
}


def _valid_ksef_number(value: Any) -> str:
    number = str(value or "").strip()
    return "" if number.casefold() in {"nan", "none", "null", "<na>", "n/a"} else number


def ksef_number_date(number: str) -> str:
    """Data nadania numeru KSeF (RRRR-MM-DD z jego środkowego członu), inaczej dziś."""
    parts = str(number or "").split("-")
    if len(parts) >= 3 and re.fullmatch(r"\d{8}", parts[1]):
        try:
            return datetime.strptime(parts[1], "%Y%m%d").strftime("%Y-%m-%d 00:00:00")
        except ValueError:
            pass
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _local_name(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _children(element: Optional[ET.Element], name: str) -> list[ET.Element]:
    return [child for child in element if _local_name(child) == name] if element is not None else []


def _payment_method(payment: Optional[ET.Element]) -> str:
    if payment is None:
        return ""
    # Installment entries can specify a different form from the invoice.
    fields = {_local_name(element): (element.text or "").strip() for element in payment}
    if fields.get("PlatnoscInna") == "1":
        return fields.get("OpisPlatnosci") or "Inna"
    return PAYMENT_METHODS.get(fields.get("FormaPlatnosci"), "")


def _payment_terms(fa: ET.Element, payment: Optional[ET.Element]) -> tuple[Optional[str], str]:
    terms = _children(payment, "TerminPlatnosci") or _children(fa, "TerminPlatnosci")
    dates, descriptions = [], []
    for term in terms:
        raw_date = _text(term, "Termin")[:10]
        try:
            explicit_date = date.fromisoformat(raw_date).isoformat()
        except ValueError:
            explicit_date = None
        if explicit_date:
            dates.append(explicit_date)
        detail = _child(term, "TerminOpis")
        description = " ".join(filter(None, (_text(detail, field) for field in (
            "Ilosc", "Jednostka", "ZdarzeniePoczatkowe",
        ))))
        if explicit_date or description:
            descriptions.append(" – ".join(filter(None, (explicit_date, description))))
    # A reminder for the entire balance can wait until all installments fall due.
    deadline = max(dates) if dates and len(dates) == len(terms) else None
    return deadline, ", ".join(dict.fromkeys(descriptions))


def _settlement_amounts(
    fa: ET.Element, payment: Optional[ET.Element], gross: Decimal,
) -> tuple[Optional[Decimal], Optional[Decimal]]:
    settlement = _child(fa, "Rozliczenie")
    credit = _text(settlement, "DoRozliczenia")
    if credit:
        return None, _decimal(credit, "DoRozliczenia")
    explicit_due = _text(settlement, "DoZaplaty")
    due = _decimal(explicit_due, "DoZaplaty") if explicit_due else None
    base = due if due is not None else gross
    if base >= 0 and _text(payment, "ZnacznikZaplatyCzesciowej") == "1":
        paid = sum((_decimal(_text(part, "KwotaZaplatyCzesciowej"), "KwotaZaplatyCzesciowej")
                    for part in _children(payment, "ZaplataCzesciowa")), Decimal("0"))
        if paid > 0:
            due = max(Decimal("0"), base - paid)
    return due, None


def _child(element: Optional[ET.Element], name: str) -> Optional[ET.Element]:
    if element is None:
        return None
    return next((item for item in element.iter() if _local_name(item) == name), None)


def _text(element: Optional[ET.Element], name: str, default: str = "") -> str:
    item = _child(element, name)
    return (item.text or "").strip() if item is not None else default


def _decimal(value: Any, field: str, *, money=True) -> Decimal:
    try:
        number = Decimal(str(value).replace(",", "."))
        if not number.is_finite():
            raise InvalidOperation
        return number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if money else number
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise KsefError(f"Faktura KSeF ma nieprawidłową wartość pola {field}.") from exc


def _matching_amounts(invoice, data):
    try:
        return all(
            _decimal(invoice[field], field) == _decimal(data[xml_field], xml_field)
            for field, xml_field in (("kwota_netto", "net"), ("kwota_brutto", "gross"))
        )
    except KsefError:
        return False


def parse_fa3_invoice(xml: str, *, allow_buyer_without_nip=False) -> Dict[str, Any]:
    """Odczytuje dane faktury FA(3) potrzebne do lokalnej ewidencji."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise KsefError("KSeF zwrócił nieprawidłowy XML faktury.") from exc
    fa = _child(root, "Fa")
    buyer = _child(root, "Podmiot2")
    seller = _child(root, "Podmiot1")
    identity = _child(buyer, "DaneIdentyfikacyjne")
    number = _text(fa, "P_2")
    issue_date = _text(fa, "P_1")[:10]
    buyer_nip = _digits(_text(identity, "NIP"))
    if not number or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", issue_date) or (len(buyer_nip) != 10 and not (allow_buyer_without_nip and _text(identity, "BrakID") == "1")):
        raise KsefError("Faktura KSeF nie zawiera numeru, daty wystawienia lub NIP-u nabywcy.")
    positions: List[Dict[str, Any]] = []
    for row in (item for item in fa.iter() if _local_name(item) == "FaWiersz"):
        quantity = _decimal(_text(row, "P_8B", "1"), "P_8B", money=False)
        unit_net = _decimal(_text(row, "P_9A", "0"), "P_9A", money=False)
        net = _decimal(_text(row, "P_11", str(quantity * unit_net)), "P_11")
        vat_text = _text(row, "P_12", "0")
        vat_amount_text = _text(row, "P_11Vat")
        vat_amount = _decimal(vat_amount_text, "P_11Vat") if vat_amount_text else None
        try:
            vat: Any = int(Decimal(vat_text))
            gross_default = (
                str(net + vat_amount) if vat_amount is not None
                else str(net * (Decimal("1") + Decimal(vat) / 100))
            )
        except InvalidOperation:
            vat = vat_text.lower()
            gross_default = str(net + vat_amount) if vat_amount is not None else str(net)
        gross = _decimal(_text(row, "P_11A", gross_default), "P_11A")
        positions.append({
            "nazwa": _text(row, "P_7") or "Pozycja KSeF", "ilosc": float(quantity),
            "jednostka": _text(row, "P_8A") or "szt.", "cena_netto": float(unit_net),
            "vat": vat, "netto": float(net), "brutto": float(gross),
            "vat_amount": float(vat_amount) if vat_amount is not None else None, "zrodlo": "KSeF",
        })
    if not positions:
        raise KsefError(f"Faktura KSeF {number} nie zawiera pozycji.")
    total_net = sum((_decimal(item.text, _local_name(item)) for item in fa.iter()
                     if _local_name(item).startswith("P_13_") and item.text), Decimal("0.00"))
    if not total_net:
        total_net = sum((Decimal(str(item["netto"])) for item in positions), Decimal("0.00"))
    total_gross = _decimal(_text(fa, "P_15", sum(Decimal(str(item["brutto"])) for item in positions)), "P_15")
    address = _child(buyer, "Adres")
    address_pol = _child(address, "AdresPol")
    if address_pol is None:
        address_pol = address
    payment = _child(fa, "Platnosc")
    due, payment_terms = _payment_terms(fa, payment)
    legacy_due = (_text(_child(payment, "TerminPlatnosci"), "Termin")
                  or _text(_child(fa, "TerminPlatnosci"), "Termin"))[:10] or issue_date
    amount_due, amount_to_settle = _settlement_amounts(fa, payment, total_gross)
    account = (_text(_child(payment, "RachunekBankowy"), "NrRB")
               or _text(_child(fa, "RachunekBankowy"), "NrRB"))
    originals = [element for element in fa if _local_name(element) == "DaneFaKorygowanej"]
    original = originals[0] if len(originals) == 1 else None
    return {
        "number": number, "issue_date": issue_date, "sale_date": (_text(fa, "P_6") or issue_date)[:10],
        "due_date": due, "legacy_due_date": legacy_due, "payment_terms": payment_terms, "month": issue_date[:7],
        "paid_in_full": _text(payment, "Zaplacono") == "1" or _text(payment, "ZnacznikZaplatyCzesciowej") == "2",
        "payment_method": _payment_method(payment),
        "amount_due": amount_due, "amount_to_settle": amount_to_settle,
        "buyer_nip": buyer_nip, "buyer_name": _text(identity, "Nazwa"),
        "seller_nip": _digits(_text(_child(seller, "DaneIdentyfikacyjne"), "NIP")),
        "seller_name": _text(_child(seller, "DaneIdentyfikacyjne"), "Nazwa"),
        "seller_country": _text(_child(seller, "Adres"), "KodKraju", "PL"),
        "seller_email": _text(_child(seller, "DaneKontaktowe"), "Email"),
        "buyer_email": _text(_child(buyer, "DaneKontaktowe"), "Email"),
        "seller_address": " ".join(filter(None, (_text(_child(seller, "Adres"), "AdresL1"), _text(_child(seller, "Adres"), "AdresL2")))),
        "account": account,
        "buyer_country": _text(address_pol, "KodKraju", "PL"),
        "buyer_address": _text(address_pol, "AdresL1"), "buyer_address_2": _text(address_pol, "AdresL2"),
        "net": total_net.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "gross": total_gross,
        "positions": positions, "kind": _text(fa, "RodzajFaktury", "VAT"),
        "correction_reason": _text(fa, "PrzyczynaKorekty"),
        "corrected_number": _text(original, "NrFaKorygowanej"),
        "corrected_ksef_number": _text(original, "NrKSeFFaKorygowanej"),
        "corrected_issue_date": _text(original, "DataWystFaKorygowanej"),
        "currency": _text(fa, "KodWaluty", "PLN"),
    }


def _upsert_downloaded_invoice(
    data: Dict[str, Any], ksef_number: str, company_id: Optional[int] = None,
    contractor_id: Optional[int] = None,
) -> tuple[str, int]:
    """Importuje fakturę lub dopisuje identyfikatory do rozpoznanego dokumentu."""
    ksef_number = _valid_ksef_number(ksef_number)
    if not ksef_number:
        raise KsefError("Faktura nie ma prawidłowego numeru KSeF.")
    if data["currency"] != "PLN" or data["kind"] not in INVOICE_KINDS:
        raise KsefError("Waluta lub rodzaj faktury KSeF nie jest obsługiwany przez lokalną ewidencję.")
    ksef_date = data.get("ksef_date") or ksef_number_date(ksef_number)
    buyer_email = data.get("buyer_email") or None
    paid_in_full = data.get("paid_in_full") is True
    conn = get_conn()
    try:
        conn.execute("SELECT pg_advisory_xact_lock(748202)")
        if conn.execute(
            'SELECT 1 FROM faktury_kosz WHERE ksef_numer=%s AND restored_at IS NULL LIMIT 1', (ksef_number,),
        ).fetchone():
            return "w_koszu", 0
        owner_column = "firma_id"
        if contractor_id is not None:
            companies = conn.execute("SELECT * FROM kontrahenci WHERE id = %s FOR UPDATE", (contractor_id,)).fetchall()
            owner_column = "kontrahent_id"
        elif company_id is not None:
            companies = conn.execute("SELECT * FROM firmy WHERE id = %s FOR UPDATE", (company_id,)).fetchall()
        else:
            companies = conn.execute(
                "SELECT * FROM firmy WHERE regexp_replace(COALESCE(nip, ''), '[^0-9]', '', 'g') = %s ORDER BY id FOR UPDATE",
                (data["buyer_nip"],),
            ).fetchall()
            if not companies and data["buyer_nip"]:
                # Sprzedaż dla podmiotu spoza klientów biura: dopasowanie do kartoteki kontrahentów.
                companies = conn.execute(
                    "SELECT * FROM kontrahenci WHERE regexp_replace(COALESCE(nip, ''), '[^0-9]', '', 'g') = %s "
                    "ORDER BY id FOR UPDATE", (data["buyer_nip"],),
                ).fetchall()
                owner_column = "kontrahent_id"
        if len(companies) != 1:
            conn.rollback()
            return ("brak_firmy" if not companies else "niejednoznaczna_firma", 0)
        company = dict(companies[0])
        local_kind = INVOICE_KINDS[data["kind"]]
        # Kryteria mają ścisły priorytet. Łączenie ich przez OR zwracało dwa
        # różne rekordy: dokument już oznaczony numerem KSeF i lokalny dokument
        # o tym samym numerze faktury.
        existing = conn.execute(
            "SELECT * FROM faktury WHERE ksef_numer = %s ORDER BY id LIMIT 1 FOR UPDATE",
            (ksef_number,),
        ).fetchall()
        if existing and (existing[0][owner_column] != company["id"] or existing[0]["cancelled_at"]):
            return "niejednoznaczna_faktura", 0
        if not existing:
            numbered = conn.execute(
                f"SELECT * FROM faktury WHERE {owner_column} = %s AND rodzaj = %s "
                "AND lower(trim(COALESCE(numer, ''))) = lower(trim(%s)) "
                "AND cancelled_at IS NULL ORDER BY id FOR UPDATE",
                (company["id"], local_kind, data["number"]),
            ).fetchall()
            if numbered:
                existing = [row for row in numbered if row["miesiac"] == data["month"]] or numbered
        # The same customer can have separate invoices for the same amount and month.
        # If neither document number matches, import the XML into a separate row.
        if len(existing) > 1 or (existing and existing[0]["ksef_numer"] not in (None, "", ksef_number)):
            return "niejednoznaczna_faktura", 0
        if existing and not _matching_amounts(existing[0], data):
            return "rozbieznosc_kwot", 0
        address = data["buyer_address"]
        postal = ""
        city = data["buyer_address_2"]
        match = re.match(r"^\s*(\d{2}-\d{3})\s+(.+)$", city)
        if match:
            postal, city = match.groups()
        origin = None
        if local_kind == "korekta":
            origin = Jsonb({field: value for field in ('number', 'ksef_number', 'issue_date')
                            if (value := str(data.get(f'corrected_{field}') or '').strip())})
        company_id = company["id"] if owner_column == "firma_id" else None
        contractor_id = company["id"] if owner_column == "kontrahent_id" else None
        values = (
            company_id, contractor_id,
            data["month"], float(data["net"]), float(data["gross"]),
            data["issue_date"], data["sale_date"], data["due_date"],
            company.get("nazwa_skrocona") or data["buyer_name"], data["buyer_name"], address,
            postal, city, data["buyer_nip"], data["buyer_country"],
            json.dumps(data["positions"], ensure_ascii=False), data["number"], ksef_number,
            data.get("seller_nip") or None, data.get("invoice_hash") or None,
            local_kind, origin, data.get("correction_reason") or None, buyer_email, paid_in_full,
        )
        if existing:
            invoice_id = existing[0]["id"]
            if not (existing[0]["numer"] or "").strip() and not existing[0]["eksportowana"]:
                try:
                    _reserve_number(conn, invoice_id, data["number"])
                except ValueError:
                    return "niejednoznaczna_faktura", 0
                conn.execute("UPDATE faktury SET numer=%s WHERE id=%s", (data["number"], invoice_id))
            # Ponowny import może zastąpić termin zapisany wcześniej przez parser.
            conn.execute("""
                UPDATE faktury SET ksef_numer=%s, ksef_nip_wysylki=%s, ksef_hash_faktury=%s,
                    ksef_data=%s, eksportowana=1, status='wystawiona',
                    ksef_correction_origin=COALESCE(%s, ksef_correction_origin),
                    nabywca_email=COALESCE(NULLIF(trim(nabywca_email), ''), %s), ksef_paid_in_full=%s,
                    termin_platnosci=CASE WHEN ksef_numer = %s AND
                        (termin_platnosci = %s OR NULLIF(termin_platnosci, '') IS NULL)
                        THEN %s ELSE termin_platnosci END,
                    data_eksportu=COALESCE(data_eksportu, to_char(now(), 'YYYY-MM-DD HH24:MI:SS')),
                    updated_at=to_char(now(), 'YYYY-MM-DD HH24:MI:SS') WHERE id=%s
            """, (ksef_number, data.get("seller_nip") or None, data.get("invoice_hash") or None,
                  ksef_date, origin, buyer_email, paid_in_full,
                  ksef_number, data.get("legacy_due_date"), data["due_date"], invoice_id))
            action = "zaktualizowane"
        else:
            invoice_id = conn.execute("""
                INSERT INTO faktury (firma_id, kontrahent_id, reczna, miesiac, kwota_netto, kwota_brutto,
                    data_wystawienia, data_sprzedazy, termin_platnosci, nabywca_skrocona,
                    nabywca_pelna, nabywca_adres, nabywca_kod, nabywca_miasto, nabywca_nip,
                    nabywca_kraj, pozycje_json, numer, ksef_numer, ksef_nip_wysylki,
                    ksef_hash_faktury, rodzaj, ksef_correction_origin, przyczyna_korekty,
                    nabywca_email, ksef_paid_in_full, ksef_data, eksportowana, status, data_eksportu)
                VALUES (%s, %s, 1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1,
                    'wystawiona', to_char(now(), 'YYYY-MM-DD HH24:MI:SS')) RETURNING id
            """, values + (ksef_date,)).fetchone()[0]
            action = "utworzone"
        link_imported_corrections(conn, company_id=company_id, contractor_id=contractor_id)
        conn.commit()
        return action, int(invoice_id)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@office_endpoint('app.invoices.ksef_sync.assign_downloaded_invoice')
def assign_downloaded_invoice(
    data: Dict[str, Any], ksef_number: str, company_id: Optional[int] = None,
    contractor_id: Optional[int] = None,
) -> tuple[str, int]:
    """Ręcznie przypisuje pobrany dokument KSeF do firmy lub kontrahenta wybranego przez użytkownika."""
    return _upsert_downloaded_invoice(data, ksef_number, company_id=company_id, contractor_id=contractor_id)


@office_endpoint('app.invoices.ksef_sync.save_ksef_credentials')
def save_ksef_credentials(nip: str, token: Optional[str], environment: str = "prod") -> None:
    if environment not in ENVIRONMENTS:
        raise ValueError(f"Nieznane środowisko KSeF: {environment}")
    set_setting(NIP_KEY, "".join(ch for ch in nip if ch.isdigit()))
    set_setting(ENV_KEY, environment)
    if token:
        set_setting(TOKEN_KEY, encrypt_password(token.strip()))


@office_endpoint('app.invoices.ksef_sync.is_configured')
def is_configured() -> bool:
    from app.invoices.ksef_credentials import load_credentials

    return bool(get_setting(NIP_KEY) and load_credentials())


def client_from_settings() -> KsefClient:
    if not is_configured():
        raise KsefError("Skonfiguruj NIP oraz certyfikat KSeF z kluczem prywatnym. Token KSeF nie jest używany.")
    from app.invoices.ksef_credentials import load_credentials

    cred = load_credentials()
    if not cred:
        raise KsefError("Brak certyfikatu i klucza prywatnego KSeF.")
    return KsefClient(
        get_setting(NIP_KEY),
        "",
        get_setting(ENV_KEY) or "prod",
        certificate=cred["certificate"],
        private_key=cred["private_key"],
    )


def _windows(start: datetime, end: datetime):
    cursor = start
    while cursor < end:
        yield cursor, min(cursor + timedelta(days=WINDOW_DAYS), end)
        cursor += timedelta(days=WINDOW_DAYS)


def _already_imported_ksef_numbers(numbers: List[str], *, force=False) -> set[str]:
    if not numbers:
        return set()
    conn = get_conn()
    try:
        conn.execute("SELECT pg_advisory_xact_lock(748202)")
        link_imported_corrections(conn, ksef_numbers=numbers)
        rows = conn.execute(
            "SELECT ksef_numer FROM faktury_kosz WHERE ksef_numer = ANY(%s) AND restored_at IS NULL "
            "UNION ALL SELECT ksef_numer FROM faktury WHERE NOT %s AND ksef_numer = ANY(%s) "
            "AND COALESCE(ksef_hash_faktury, '') <> '' AND COALESCE(ksef_nip_wysylki, '') <> '' "
            "AND COALESCE(data_wystawienia, '') <> '' "
            "AND ksef_paid_in_full IS NOT NULL "
            "AND (rodzaj <> 'korekta' OR korygowana_faktura_id IS NOT NULL OR ksef_correction_origin IS NOT NULL)",
            (numbers, force, numbers),
        ).fetchall()
        conn.commit()
        return {row["ksef_numer"] for row in rows if row["ksef_numer"]}
    finally:
        conn.close()


def _company_count_for_nips(nips: set[str]) -> Dict[str, int]:
    if not nips:
        return {}
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT regexp_replace(COALESCE(nip, ''), '[^0-9]', '', 'g') AS nip, COUNT(*) AS amount "
            "FROM firmy WHERE regexp_replace(COALESCE(nip, ''), '[^0-9]', '', 'g') = ANY(%s) "
            "GROUP BY regexp_replace(COALESCE(nip, ''), '[^0-9]', '', 'g')",
            (list(nips),),
        ).fetchall()
        return {row["nip"]: int(row["amount"]) for row in rows}
    finally:
        conn.close()


def _metadata_buyer_nip(meta: Dict[str, Any]) -> str:
    return _digits(((meta.get("buyer") or {}).get("identifier") or {}).get("value"))


@office_endpoint('app.invoices.ksef_sync.sync_issued_invoices')
def sync_issued_invoices(
    date_from: datetime,
    date_to: Optional[datetime] = None,
    client: Optional[KsefClient] = None,
    xml_dir: Optional[Path] = None,
    progress=None,
    buyer_nip: Optional[str] = None,
    invoice_number: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Pobiera sprzedaż z KSeF i wiąże pasujące faktury lokalne z dokumentami FA(3).

    buyer_nip / invoice_number zawężają pobieranie do jednej firmy lub faktury.
    force pobiera ponownie także faktury już zapisane lokalnie.
    """
    client = client or client_from_settings()
    end = date_to or datetime.now(timezone.utc)
    if date_from.tzinfo is None:
        date_from = date_from.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)

    # Najpierw pobieramy całą listę. KSeF potrafi zwrócić ten sam
    # dokument na granicy stron/okien, więc numer KSeF jest kluczem deduplikacji.
    wanted_nip = _digits(buyer_nip)
    wanted_number = (invoice_number or "").strip().casefold()
    metadata: Dict[str, Dict[str, Any]] = {}
    missing_number: List[str] = []
    for window_start, window_end in _windows(date_from, end):
        for meta in client.query_invoices(window_start, window_end):
            if wanted_nip and _metadata_buyer_nip(meta) != wanted_nip:
                continue
            if wanted_number and wanted_number not in (
                f"{meta.get('invoiceNumber') or ''} {meta.get('ksefNumber') or ''}".casefold()
            ):
                continue
            ksef_number = _valid_ksef_number(meta.get("ksefNumber"))
            if not ksef_number:
                missing_number.append(meta.get("invoiceNumber") or "(bez numeru)")
                continue
            metadata.setdefault(ksef_number, meta)

    existing_numbers = _already_imported_ksef_numbers(list(metadata), force=force)
    matched: List[str] = []
    unmatched: List[str] = []
    created: List[str] = []
    updated: List[str] = []
    skipped: List[str] = []
    unmatched_details: List[Dict[str, Any]] = []
    unmatched.extend(missing_number)
    candidates_for_xml = [
        number for number, meta in metadata.items()
        if number not in existing_numbers
    ]
    package_files: Optional[Dict[str, bytes]] = None
    if not (wanted_nip or wanted_number) and len(candidates_for_xml) > BATCH_EXPORT_THRESHOLD:
        try:
            exported = client.export_invoice_package(
                date_from, end, progress=(lambda text: progress(0, len(metadata), text)) if progress else None,
            )
        except KsefError as error:
            logger.warning("ksef_package_download_failed error_type=%s", type(error).__name__)
            if progress:
                progress(0, len(metadata), "Nie udało się pobrać paczki. Pobieranie pojedynczych faktur.")
        else:
            package_files = exported["files"]
            if progress:
                progress(0, len(metadata), f"Pobrano paczkę: {len(package_files)} faktur XML")
    total = len(metadata)
    if progress:
        progress(0, total, f"Znaleziono {total} faktur sprzedaży w KSeF")
    for index, (ksef_number, meta) in enumerate(metadata.items(), 1):
        label = meta.get("invoiceNumber") or ksef_number
        if ksef_number in existing_numbers:
            skipped.append(ksef_number)
            if progress:
                progress(index, total, f"{label}: już zapisano lokalnie")
            continue
        if progress:
            progress(index - 1, total, f"Pobieranie {label}")
        xml_bytes = package_files.get(ksef_number) if package_files is not None else None
        if xml_bytes is None:
            try:
                xml_bytes = client.download_invoice_bytes(ksef_number)
            except KsefError as error:
                unmatched.append(f"{label} — nie udało się pobrać XML-a z KSeF")
                logger.warning("ksef_invoice_download_failed error_type=%s", type(error).__name__)
                if progress:
                    progress(index, total, f"{label}: błąd pobierania XML")
                continue
        try:
            xml = xml_bytes.decode("utf-8-sig")
            data = parse_fa3_invoice(xml)
        except KsefError as exc:
            unmatched.append(f"{label} — {exc}")
            if progress:
                progress(index, total, f"{label}: błąd XML")
            continue
        except UnicodeDecodeError:
            unmatched.append(f"{label} — KSeF zwrócił XML w nieobsługiwanym kodowaniu")
            if progress:
                progress(index, total, f"{label}: błędne kodowanie XML")
            continue
        data["invoice_hash"] = base64.b64encode(hashlib.sha256(xml_bytes).digest()).decode("ascii")
        if data["currency"] != "PLN":
            unmatched.append(f"{label} — waluta {data['currency']} nie jest obsługiwana przez lokalną ewidencję")
            if progress:
                progress(index, total, f"{label}: nieobsługiwana waluta")
            continue
        if data["kind"] not in INVOICE_KINDS:
            unmatched.append(f"{label} — typ KSeF {data['kind']} wymaga osobnego importu")
            if progress:
                progress(index, total, f"{label}: typ {data['kind']} pominięty")
            continue
        action, _invoice_id = _upsert_downloaded_invoice(data, ksef_number)
        if action == "w_koszu":
            skipped.append(ksef_number)
            if progress:
                progress(index, total, f"{label}: faktura w koszu")
            continue
        if action not in ("utworzone", "zaktualizowane"):
            reason = {
                "brak_firmy": "brak firmy o NIP-ie nabywcy",
                "niejednoznaczna_firma": "kilka firm ma ten sam NIP",
                "niejednoznaczna_faktura": "niejednoznaczna lub sprzeczna tożsamość lokalnej faktury",
                "rozbieznosc_kwot": "kwoty w KSeF różnią się od kwot lokalnej faktury",
            }.get(action, action)
            unmatched.append(f"{label} — {reason}")
            if action in ("brak_firmy", "niejednoznaczna_firma", "niejednoznaczna_faktura"):
                unmatched_details.append({
                    "ksef_number": ksef_number, "invoice_number": data["number"],
                    "buyer_nip": data["buyer_nip"], "buyer_name": data["buyer_name"],
                    "reason": reason, "data": data,
                })
            if progress:
                progress(index, total, f"{label}: {reason}")
            continue
        matched.append(ksef_number)
        (created if action == "utworzone" else updated).append(ksef_number)
        if xml_dir:
            xml_dir.mkdir(parents=True, exist_ok=True)
            (xml_dir / f"{ksef_number}.xml").write_bytes(xml_bytes)
        if progress:
            progress(index, total, f"{label}: zapisano")
    return {"dopasowane": matched, "utworzone": created, "zaktualizowane": updated,
            "pominiete": skipped, "niedopasowane": unmatched,
            "niedopasowane_szczegoly": unmatched_details, "znalezione": len(metadata)}


def _take_match(
    candidates: List[Dict[str, Any]],
    meta: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Porównuje numer bez rozróżniania wielkości liter, NIP i kwotę.

    Brak numeru wymaga jednoznacznego wyniku w odpowiednim miesiącu;
    sam NIP nie wystarcza do przypisania numeru KSeF.
    """
    buyer_nip = _digits(((meta.get("buyer") or {}).get("identifier") or {}).get("value"))
    invoice_number = str(meta.get("invoiceNumber") or "").strip()
    if not buyer_nip or (meta.get("currency") or "PLN") != "PLN":
        logger.warning("NO MATCH invoice=%s nip=%s", invoice_number, buyer_nip)
        return None
    try:
        gross = Decimal(str(meta.get("grossAmount"))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        matches = [invoice for invoice in candidates
                   if _digits(invoice.get("firma_nip")) == buyer_nip
                   and Decimal(str(invoice.get("kwota_brutto"))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == gross]
    except (InvalidOperation, TypeError, ValueError):
        logger.warning("NO MATCH invoice=%s nip=%s: nieprawidłowa kwota", invoice_number, buyer_nip)
        return None
    logger.warning("KSEF invoice=%s nip=%s gross=%s", invoice_number, buyer_nip, gross)
    exact = [invoice for invoice in matches
             if invoice_number and str(invoice.get("numer") or "").strip().casefold() == invoice_number.casefold()]
    if exact:
        matches = exact
    else:
        # Nie zastępuj innego istniejącego numeru ani nie przypisuj faktury
        # tylko po NIP: klient może mieć wiele faktur o tej samej kwocie.
        matches = [invoice for invoice in matches if not str(invoice.get("numer") or "").strip()]
        issue_month = str(meta.get("issueDate") or "")[:7]
        if issue_month:
            matches = [invoice for invoice in matches if invoice.get("miesiac") == issue_month]
    if len(matches) != 1:
        logger.warning("NO MATCH invoice=%s nip=%s", invoice_number, buyer_nip)
        return None
    candidates.remove(matches[0])
    logger.warning("MATCH NUMBER %s" if exact else "MATCH NIP %s",
                   matches[0].get("numer") if exact else buyer_nip)
    return matches[0]


def _merge_sync_results(parts: List[Dict[str, Any]]) -> Dict[str, Any]:
    merged: Dict[str, Any] = {key: [] for key in (
        "dopasowane", "utworzone", "zaktualizowane", "pominiete", "niedopasowane", "niedopasowane_szczegoly")}
    merged["znalezione"] = 0
    for part in parts:
        for key in merged:
            if key == "znalezione":
                merged[key] += int(part.get(key) or 0)
            else:
                merged[key].extend(part.get(key) or [])
    return merged


def months_of_period(period: str, today: Optional[datetime] = None) -> List[str]:
    """'RRRR-MM' -> [miesiąc]; 'RRRR' -> kolejne miesiące roku (bez przyszłych)."""
    if len(period) == 7:
        return [period]
    today = today or datetime.now(timezone.utc)
    year = int(period[:4])
    last = 12 if year < today.year else (today.month if year == today.year else 0)
    return [f"{year:04d}-{month:02d}" for month in range(1, last + 1)]


@office_endpoint('app.invoices.ksef_sync.sync_month')
def sync_month(miesiac: str, xml_dir: Optional[Path] = None, client: Optional[KsefClient] = None,
               progress=None, **filters) -> Dict[str, Any]:
    """miesiac: 'RRRR-MM' albo 'RRRR'. Cały rok jest pobierany osobno miesiąc po miesiącu,
    bo KSeF ogranicza zakres pojedynczego zapytania do 3 miesięcy."""
    months = months_of_period(miesiac)
    if len(miesiac) != 7:
        if not months:
            raise KsefError("Nie można pobierać faktur z przyszłego roku.")
        client = client or client_from_settings()
    parts = []
    for index, month in enumerate(months):
        start = datetime.strptime(month, "%Y-%m").replace(tzinfo=timezone.utc)
        end = (start + timedelta(days=32)).replace(day=1)
        month_progress = progress
        if progress and len(months) > 1:
            def month_progress(done, total, text, _month=month, _index=index):
                progress(done, total, f"[{_month}, {_index + 1}/{len(months)}] {text}")
        parts.append(sync_issued_invoices(start, end - timedelta(seconds=1), client=client, xml_dir=xml_dir,
                                          progress=month_progress, **filters))
    return parts[0] if len(parts) == 1 else _merge_sync_results(parts)
