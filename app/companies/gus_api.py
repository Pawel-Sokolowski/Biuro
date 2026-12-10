"""Klient GUS BIR1 (wyszukiwarka REGON) - dane firmy po NIP.

Konfiguracja w pliku .env:
    GUS_API_KEY  klucz użytkownika (po rejestracji w GUS)
    GUS_API_URL  opcjonalnie adres usługi (domyślnie produkcyjny; dla klucza
                 testowego użyj https://wyszukiwarkaregontest.stat.gov.pl/wsBIR/UslugaBIRzewnPubl.svc)
"""
from app.remote.boundary import endpoint as office_endpoint
import html
import os
import re
import xml.etree.ElementTree as ET
from typing import Any, Dict, Optional

import requests

from app.utils.env_config import load_environment
from app.companies.address_parsing import split_street_address

load_environment()

DEFAULT_GUS_URL = "https://wyszukiwarkaregon.stat.gov.pl/wsBIR/UslugaBIRzewnPubl.svc"
_NS = "http://CIS/BIR/PUBL/2014/07"
_DATA_NS = "http://CIS/BIR/PUBL/2014/07/DataContract"
_TIMEOUT = 15


class GusError(Exception):
    pass


def _config():
    key = (os.getenv("GUS_API_KEY") or "").strip()
    url = (os.getenv("GUS_API_URL") or "").strip() or DEFAULT_GUS_URL
    return key, url


def _envelope(url: str, action: str, body: str) -> bytes:
    return (
        '<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope" '
        f'xmlns:ns="{_NS}" xmlns:dat="{_DATA_NS}">'
        '<soap:Header xmlns:wsa="http://www.w3.org/2005/08/addressing">'
        f"<wsa:To>{url}</wsa:To>"
        f"<wsa:Action>{_NS}/IUslugaBIRzewnPubl/{action}</wsa:Action>"
        f"</soap:Header><soap:Body>{body}</soap:Body></soap:Envelope>"
    ).encode("utf-8")


def _call(url: str, action: str, body: str, sid: Optional[str] = None) -> str:
    headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
    if sid:
        headers["sid"] = sid
    response = requests.post(url, data=_envelope(url, action, body), headers=headers, timeout=_TIMEOUT)
    if response.status_code != 200:
        raise GusError(f"Usługa GUS zwróciła błąd HTTP {response.status_code}.")
    return response.text


def _result(text: str, tag: str) -> str:
    """Wyciąga treść <tag> z odpowiedzi SOAP (także w formie multipart/MTOM)."""
    match = re.search(rf"<(?:\w+:)?{tag}[^>]*>(.*?)</(?:\w+:)?{tag}>", text, re.S)
    return html.unescape(match.group(1)).strip() if match else ""


def _text(node: ET.Element, name: str) -> str:
    # Obsługa zarówno zwykłych znaczników, jak i odpowiedzi z przestrzenią XML.
    child = next((item for item in node if item.tag.rsplit("}", 1)[-1] == name), None)
    return (child.text or "").strip() if child is not None else ""


def _first_dane(xml_text: str) -> Optional[ET.Element]:
    """BIR zwraca zarówno <dane>, jak i <root><dane>...</dane></root>."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    if root.tag.rsplit("}", 1)[-1] == "dane":
        return root
    return next(
        (item for item in root.iter() if item.tag.rsplit("}", 1)[-1] == "dane"),
        None,
    )


def parse_search_result(xml_text: str) -> Optional[Dict[str, Any]]:
    """Zamienia odpowiedź DaneSzukajPodmioty na słownik pól formularza firmy."""
    if not xml_text:
        return None
    node = _first_dane(xml_text)
    if node is None:
        return None

    kod = _text(node, "KodPocztowy")
    if re.fullmatch(r"\d{5}", kod):
        kod = f"{kod[:2]}-{kod[2:]}"

    ulica = _text(node, "Ulica")
    budynek = _text(node, "NrNieruchomosci")
    lokal = _text(node, "NrLokalu")
    ulica, budynek, lokal = split_street_address(ulica, budynek, lokal)

    miasto = _text(node, "Miejscowosc")
    return {
        "nazwa": _text(node, "Nazwa"),
        "nip": _text(node, "Nip"),
        "regon": _text(node, "Regon"),
        "dz_miasto": miasto,
        "dz_kod": kod,
        "dz_ulica": ulica,
        "dz_budynek": budynek,
        "dz_lokal": lokal,
        "dz_wojewodztwo": _text(node, "Wojewodztwo").lower(),
        "dz_powiat": _text(node, "Powiat"),
        "dz_gmina": _text(node, "Gmina"),
        "dz_kraj": "Polska",
        "typ": _text(node, "Typ"),
    }


def parse_legal_report(xml_text: str) -> Dict[str, str]:
    """Numer KRS w GUS pochodzi z pełnego raportu jednostki prawnej, nie z wyszukania."""
    if not xml_text:
        return {}
    node = _first_dane(xml_text)
    if node is None:
        return {}

    registry = _text(node, "praw_rodzajRejestruEwidencji_Nazwa")
    registry_organ = _text(node, "praw_organRejestrowy_Nazwa")
    number = _text(node, "praw_numerWrejestrzeEwidencji")
    result = {
        "gus_rodzaj_rejestru": registry,
        "gus_numer_w_rejestrze": number,
        "gus_organ_rejestrowy": registry_organ,
        "gus_forma_prawna": _text(node, "praw_szczegolnaFormaPrawna_Nazwa"),
    }

    # W GUS pole "rodzaj rejestru" nie zawsze ma dosłownie nazwę KRS.
    # "REJESTR PRZEDSIĘBIORCÓW" to część KRS. Nie wolno jednak przyjąć
    # numeru dowolnej ewidencji (np. CEIDG) jako numeru KRS.
    registry_upper = " ".join(registry.upper().split())
    organ_upper = " ".join(registry_organ.upper().split())
    is_krs_register = (
        "KRAJOWY REJESTR SĄDOWY" in registry_upper
        or "REJESTR PRZEDSIĘBIORCÓW" in registry_upper
        or (
            "REJESTR STOWARZYSZEŃ" in registry_upper
            and "KRAJOWEGO REJESTRU SĄDOWEGO" in organ_upper
        )
    )
    if is_krs_register and re.fullmatch(r"\d{1,10}", number):
        result["krs"] = number.zfill(10)
    return result


@office_endpoint('app.companies.gus_api.get_gus_firma_by_nip')
def get_gus_firma_by_nip(nip: str) -> Dict[str, Any]:
    """Zwraca dane firmy z GUS albo {"error": True, "message": ...}."""
    key, url = _config()
    if not key:
        return {"error": True, "message": "Brak GUS_API_KEY w konfiguracji procesu, który obsługuje zapytanie."}

    nip = "".join(ch for ch in (nip or "") if ch.isdigit())
    if len(nip) != 10:
        return {"error": True, "message": "NIP musi składać się z 10 cyfr."}

    try:
        login = _call(url, "Zaloguj", f"<ns:Zaloguj><ns:pKluczUzytkownika>{html.escape(key)}</ns:pKluczUzytkownika></ns:Zaloguj>")
        sid = _result(login, "ZalogujResult")
        if not sid:
            return {"error": True, "message": "GUS nie zwrócił identyfikatora sesji po logowaniu. Sprawdź klucz GUS_API_KEY i odpowiadający mu adres GUS_API_URL."}

        search = _call(
            url,
            "DaneSzukajPodmioty",
            "<ns:DaneSzukajPodmioty><ns:pParametryWyszukiwania>"
            f"<dat:Nip>{nip}</dat:Nip>"
            "</ns:pParametryWyszukiwania></ns:DaneSzukajPodmioty>",
            sid=sid,
        )
        data = parse_search_result(_result(search, "DaneSzukajPodmiotyResult"))
        if data and data.get("typ") == "P" and data.get("regon"):
            # BIR1.2 jest bieżącą wersją raportu, BIR1.1 i starszy
            # wariant pozostają jako fallback dla zgodności.
            for report_name in ("BIR12OsPrawna", "BIR11OsPrawna", "PublDaneRaportPrawna"):
                try:
                    report = _call(
                        url, "DanePobierzPelnyRaport",
                        "<ns:DanePobierzPelnyRaport>"
                        f"<ns:pRegon>{html.escape(data['regon'])}</ns:pRegon>"
                        f"<ns:pNazwaRaportu>{report_name}</ns:pNazwaRaportu>"
                        "</ns:DanePobierzPelnyRaport>",
                        sid=sid,
                    )
                    details = parse_legal_report(_result(report, "DanePobierzPelnyRaportResult"))
                    if details:
                        data.update(details)
                        if details.get("krs"):
                            break
                except (requests.RequestException, GusError):
                    continue
    except requests.RequestException as exc:
        return {"error": True, "message": f"Brak połączenia z GUS: {exc}"}
    except GusError as exc:
        return {"error": True, "message": str(exc)}

    if not data:
        return {"error": True, "message": "Nie znaleziono firmy o podanym NIP w GUS."}
    return data
