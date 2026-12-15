from app.remote.boundary import endpoint as office_endpoint
from html import unescape
import os

import requests

from app.companies.company_names import clean_company_name
from app.companies.address_parsing import split_street_address
from app.utils.env_config import load_environment
from app.utils.parsing import normalize_identifier

load_environment()

DEFAULT_CEIDG_URL = "https://dane.biznes.gov.pl/api/ceidg/v3"
CEIDG_UNAVAILABLE = "Hurtownia danych CEIDG jest czasowo niedostępna. Spróbuj ponownie później."


class CeidgRetryLater(ValueError):
    """The remaining requests in the current batch would hit the same service error."""


def ceidg_settings():
    key = (os.getenv("CEIDG_API_KEY") or "").strip()
    if key.lower().startswith("bearer "):
        key = key[7:].strip()
    url = (os.getenv("CEIDG_BASE_URL") or "").strip() or DEFAULT_CEIDG_URL
    if url.startswith(r"https\://"):
        url = url.replace(r"https\://", "https://", 1)
    return key, url.rstrip("/")


def _records(path, params, result_key):
    key, base_url = ceidg_settings()
    if not key:
        raise ValueError("Brak CEIDG_API_KEY w konfiguracji procesu, który obsługuje zapytanie.")
    try:
        response = requests.get(f"{base_url}/{path}", params=params, headers={"Authorization": "Bearer " + key},
                                timeout=10)
    except requests.RequestException:
        raise CeidgRetryLater("Brak połączenia z CEIDG z procesu Biuro. Sprawdź dostęp do rejestru i CEIDG_BASE_URL.") from None
    if response.status_code in (401, 403):
        raise CeidgRetryLater(f"CEIDG odrzucił klucz API (HTTP {response.status_code}).")
    if response.status_code == 204:
        return []
    if response.status_code == 503:
        raise CeidgRetryLater(CEIDG_UNAVAILABLE)
    if response.status_code == 429:
        raise CeidgRetryLater("CEIDG ogranicza liczbę zapytań (HTTP 429). Spróbuj ponownie później.")
    if response.status_code != 200:
        raise ValueError(f"CEIDG zwrócił błąd HTTP {response.status_code}.")
    try:
        data = response.json()
    except ValueError:
        body = " ".join(unescape(response.text).casefold().split())
        if "hurtownia danych jest czasowo niedostępna" in body:
            raise CeidgRetryLater(CEIDG_UNAVAILABLE) from None
        if "text/html" in response.headers.get("Content-Type", "").lower() or body.startswith(("<html", "<!doctype html")):
            raise ValueError("CEIDG zwrócił stronę HTML (HTTP 200). Sprawdź CEIDG_BASE_URL.") from None
        raise ValueError("CEIDG zwrócił odpowiedź w nieprawidłowym formacie. Sprawdź CEIDG_BASE_URL.") from None
    records = data.get(result_key) if isinstance(data, dict) else None
    if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
        raise ValueError("CEIDG zwrócił odpowiedź w nieprawidłowym formacie.")
    return records


def get_ceidg_civil_partners(nip_sc: str):
    """Wyszukuje wpisy JDG zawierające NIP wskazanej spółki cywilnej.

    To dane WSPÓLNIKÓW, nie dane adresowe/NIP samej spółki cywilnej.
    """
    nip_sc = "".join(ch for ch in str(nip_sc or "") if ch.isdigit())
    if len(nip_sc) != 10:
        return []

    partners = []
    seen = set()
    for record in _records("firmy", {"nip_sc": nip_sc, "limit": 100}, "firmy"):
        memberships = record.get("spolki")
        if not isinstance(memberships, list) or str(record.get("status") or "").strip().casefold() in (
            "wykreślony", "wykreslony",
        ):
            continue
        matches = any(
            "".join(c for c in str(company.get("nip") or "") if c.isdigit()) == nip_sc
            for company in memberships
            if isinstance(company, dict)
        )
        if not matches:
            continue
        owner = record.get("wlasciciel") or {}
        if not isinstance(owner, dict):
            continue
        owner_nip = "".join(c for c in str(owner.get("nip") or record.get("nip") or "") if c.isdigit())
        if not owner_nip or owner_nip in seen:
            continue
        seen.add(owner_nip)
        partners.append({
            "nip": owner_nip,
            "imie": owner.get("imie") or owner.get("imiona") or "",
            "nazwisko": owner.get("nazwisko") or "",
            "nazwa_dzialalnosci": record.get("nazwa") or "",
        })
    return partners


@office_endpoint('app.companies.ceidg_api.get_ceidg_firma_by_nip')
def get_ceidg_firma_by_nip(nip: str):
    try:
        firma_list = _records("firma", {"nip": nip}, "firma")
    except CeidgRetryLater as exc:
        return {"error": True, "message": str(exc), "retry_later": True}
    except ValueError as exc:
        return {"error": True, "message": str(exc)}
    if not firma_list:
        return {"error": True, "not_found": True, "message": "Nie znaleziono firmy o podanym NIP w CEIDG."}

    expected_nip = normalize_identifier(nip)
    identified = []
    for record in firma_list:
        owner = record.get("wlasciciel")
        owner_nip = owner.get("nip") if isinstance(owner, dict) else None
        if returned_nip := normalize_identifier(owner_nip or record.get("nip")):
            identified.append((returned_nip, record))
    if identified:
        firma_list = [record for returned_nip, record in identified if returned_nip == expected_nip]
        if not firma_list:
            return {"error": True, "message": "CEIDG zwrócił inny NIP niż wyszukiwany."}
    f = next((record for record in firma_list if record.get("status") == "AKTYWNY"), None)
    if f is None:
        f = max(firma_list, key=lambda record: str(record.get("dataRozpoczecia") or ""))

    dz = f.get("adresDzialalnosci") or {}
    ko = f.get("adresKorespondencyjny") or {}

    # jeśli CEIDG nie ma adresu działalności → kopiuj korespondencyjny
    if not dz.get("miasto"):
        dz = {
            "miasto": ko.get("miasto", ""),
            "kod": ko.get("kod", ""),
            "ulica": ko.get("ulica", ""),
            "budynek": ko.get("budynek", ""),
            "lokal": ko.get("lokal", ""),
            "wojewodztwo": ko.get("wojewodztwo", ""),
            "powiat": ko.get("powiat", ""),
            "gmina": ko.get("gmina", ""),
            "kraj": ko.get("kraj", "")
        }

    dz_ulica, dz_budynek, dz_lokal = split_street_address(
        dz.get("ulica"), dz.get("budynek"), dz.get("lokal")
    )
    ko_ulica, ko_budynek, ko_lokal = split_street_address(
        ko.get("ulica"), ko.get("budynek"), ko.get("lokal")
    )

    pkd_list = f.get("pkd", []) or []
    pkd_codes = [p.get("kod") for p in pkd_list if p.get("kod")]

    owner = f.get("wlasciciel")
    if not isinstance(owner, dict):
        owner = {}
    return {
        "id": f.get("id"),
        "nazwa": clean_company_name(f.get("nazwa")),
        "imie": owner.get("imie") or owner.get("imiona"),
        "nazwisko": owner.get("nazwisko"),
        "nip": owner.get("nip") or f.get("nip"),
        "regon": owner.get("regon"),
        "pkd": pkd_codes,
        "data_rozpoczecia": f.get("dataRozpoczecia"),
        "status": f.get("status"),
        "data_zawieszenia": f.get("dataZawieszenia"),

        "dz_miasto": dz.get("miasto", ""),
        "dz_kod": dz.get("kod", ""),
        "dz_ulica": dz_ulica,
        "dz_budynek": dz_budynek,
        "dz_lokal": dz_lokal,
        "dz_wojewodztwo": dz.get("wojewodztwo", ""),
        "dz_powiat": dz.get("powiat", ""),
        "dz_gmina": dz.get("gmina", ""),
        "dz_kraj": dz.get("kraj", ""),

        "koresp_miasto": ko.get("miasto", ""),
        "koresp_kod": ko.get("kod", ""),
        "koresp_ulica": ko_ulica,
        "koresp_budynek": ko_budynek,
        "koresp_lokal": ko_lokal,
        "koresp_wojewodztwo": ko.get("wojewodztwo", ""),
        "koresp_powiat": ko.get("powiat", ""),
        "koresp_gmina": ko.get("gmina", ""),
        "koresp_kraj": ko.get("kraj", ""),

        "telefon": f.get("telefon", ""),
        "email": f.get("email", ""),
        "www": f.get("www", ""),
        "adres_doreczen_elektronicznych": f.get("adresDoreczenElektronicznych", "")
    }
