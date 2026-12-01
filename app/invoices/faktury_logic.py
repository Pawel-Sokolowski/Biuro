from app.remote.boundary import remote_class as office_remote_class
# app/invoices/faktury_logic.py
import json
from app.utils.request_cache import scoped, cached, prime_cached
import logging
import psycopg
from app.utils.parsing import to_float
from app.invoices.positions import decimal_value, money, normalize_position, totals
from typing import List, Dict, Any, Optional, Callable
from datetime import datetime

from app.companies.company_names import company_display_name
from app.db.company_labels import company_label_sql
from app.db.dao_conn import get_conn
from app.db.dao_invoices import (
    InvoiceLockedError,
    get_invoice_for_company_month,
    create_or_update_invoice,
    generate_extra_services_invoice,
)
from app.db.dao_monthly import count_documents_for_month, get_month_contracts
from app.utils.months import previous_month
from app.utils.month_names import MONTHS_PL
from app.services.payroll_names import payroll_invoice_service_name


logger = logging.getLogger(__name__)


def _invoice_period_label(period: str) -> str:
    year, month = period.split("-")
    return f"{MONTHS_PL[int(month) - 1]} {year}r."


@office_remote_class('app.invoices.faktury_logic.FakturyLogic')
class FakturyLogic:
    _NON_BILLABLE_TIME_LINES = {"praca księgowa", "praca kadrowa"}

    # ---------------- STATUS MIESIĘCZNY ----------------
    def _get_month_status(self, firma_id: int, miesiac: str) -> Optional[dict]:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("""
            SELECT s.*, EXISTS (
                SELECT 1 FROM monthly_document_imports d
                WHERE d.firma_id = s.firma_id AND d.miesiac = s.miesiac
            ) OR EXISTS (
                SELECT 1 FROM app_settings a
                WHERE a.klucz = 'manual_document_count_' || s.firma_id || '_' || s.miesiac
            ) AS document_count_recorded
            FROM statusy_miesieczne s
            WHERE s.firma_id = %s AND s.miesiac = %s
        """, (firma_id, miesiac))
        row = cur.fetchone()
        conn.close()
        return dict(row) if row else None

    def _get_document_count_for_invoice(self, firma_id: int, miesiac: str, fallback: int) -> int:
        document_month = previous_month(miesiac)
        previous_status = self._get_month_status(firma_id, document_month)
        if previous_status and (previous_status.get("document_count_recorded") or previous_status.get("ilosc_dok")):
            return int(previous_status.get("ilosc_dok") or 0)
        imported_count = count_documents_for_month(firma_id, document_month)
        if imported_count:
            return imported_count
        if previous_status and previous_status.get("ilosc_dok") is not None:
            return int(previous_status.get("ilosc_dok") or 0)
        return int(fallback or 0)

    # ---------------- USŁUGI DODATKOWE ----------------
    def _get_extra_services(self, firma_id: int, miesiac: str) -> List[dict]:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("""
            SELECT u.nazwa, u.kategoria, u.stawka_vat, uf.ilosc, uf.cena_netto,
                   uf.id AS extra_service_row_id, uf.usluga_id, uf.jednostka
            FROM uslugi_dodatkowe_firma uf
            JOIN uslugi_dodatkowe u ON uf.usluga_id = u.id
            LEFT JOIN zadania z ON z.id = uf.zadanie_id
            LEFT JOIN faktury_uslugi_dodatkowe a ON a.extra_service_row_id = uf.id
            LEFT JOIN faktury allocated ON allocated.id = a.invoice_id
            WHERE uf.firma_id = %s AND uf.miesiac = %s AND uf.fakturowac = 1
              AND (uf.zadanie_id IS NULL OR z.status = 'Zakończone')
              AND (a.extra_service_row_id IS NULL OR COALESCE(allocated.reczna, 0) = 0)
            ORDER BY u.nazwa
        """, (firma_id, miesiac))
        rows = cur.fetchall()
        conn.close()
        return [dict(r) for r in rows] if rows else []

    # ---------------- FIRMA ----------------
    @cached
    def _get_company(self, firma_id: int) -> Optional[dict]:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute(f"SELECT f.*, {company_label_sql('f')} AS nazwa_wyswietlana FROM firmy f WHERE f.id = %s", (firma_id,))
        row = cur.fetchone()
        conn.close()
        if not row:
            return None

        company = dict(row)

        # tylko pola istniejące w schema.py
        company.setdefault("id", firma_id)
        company.setdefault("nazwa", company.get("nazwa", "<brak nazwy>"))
        company.setdefault("glowny_cennik", company.get("glowny_cennik"))
        company.setdefault("limit_dokumentow", int(company.get("limit_dokumentow") or 0))
        company.setdefault("zdrowotna", float(company.get("zdrowotna") or 0.0))
        company.setdefault("vat_czynny", int(company.get("vat_czynny") or 0))
        company.setdefault("fakturowac", int(company.get("fakturowac") or 0))

        # pola kadrowe
        company.setdefault("uop_ilosc", int(company.get("uop_ilosc") or 0))
        company.setdefault("uz_ilosc", int(company.get("uz_ilosc") or 0))
        company.setdefault("uod_ilosc", int(company.get("uod_ilosc") or 0))
        company.setdefault("uop_cennik", company.get("uop_cennik"))
        company.setdefault("uz_cennik", company.get("uz_cennik"))
        company.setdefault("uod_cennik", company.get("uod_cennik"))

        return company

    # ---------------- CENNIK ----------------
    @cached
    def _get_main_pricing(self, klucz: str) -> Optional[dict]:
        if not klucz:
            return None
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("""
            SELECT
                klucz,
                cena_netto_ksiegowosc,
                cena_brutto_ksiegowosc,
                cena_za_dokument_ponad_limit,
                zdrowotna,
                netto,
                brutto
            FROM cenniki
            WHERE klucz = %s
        """, (klucz,))
        row = cur.fetchone()
        conn.close()
        return dict(row) if row else None

    # ---------------- HELPER ----------------
    _to_float = staticmethod(to_float)

    @staticmethod
    def _accounting_vat() -> int:
        from app.db.dao_app_settings import get_setting

        raw = str(get_setting("ksiegowosc_domyslny_vat") or "23").replace("%", "").strip()
        try:
            return int(float(raw))
        except ValueError:
            return 23

    # ---------------- GENEROWANIE POZYCJI ----------------
    @staticmethod
    def _kadry_vat() -> int:
        from app.db.dao_app_settings import get_setting

        raw = str(get_setting("kadry_domyslny_vat") or "23").replace("%", "").strip()
        try:
            return int(float(raw))
        except ValueError:
            return 23

    @cached
    def _get_payroll_pricing(self, key):
        conn = get_conn()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT COALESCE(cena_netto_kadry,cena) AS cena_netto_kadry, opis "
                           "FROM cenniki_kadry WHERE klucz=%s", (key,))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def _kadry_positions(self, company: dict, stala_kwota: float) -> List[Dict[str, Any]]:
        vat = self._kadry_vat()
        mult = 1 + vat / 100

        def pos(nazwa, ilosc, netto_jedn):
            return normalize_position({
                "nazwa": nazwa,
                "ilosc": ilosc,
                "jednostka": "mc" if ilosc == 1 and stala_kwota > 0 else "szt.",
                "cena_netto": netto_jedn,
                "vat": vat,
                "kategoria": "kadry",
                "generated": True,
            })

        if stala_kwota > 0:
            return [pos("Usługa kadrowo-płacowa", 1, stala_kwota)]

        result: List[Dict[str, Any]] = []
        contract_types = ("uop", "uz", "uod")
        for prefix in contract_types:
            ilosc = int(company.get(f"{prefix}_ilosc") or 0)
            klucz = company.get(f"{prefix}_cennik")
            if ilosc <= 0 or not klucz:
                continue
            row = self._get_payroll_pricing(klucz)
            cena = self._to_float(row["cena_netto_kadry"]) if row else 0.0
            if cena > 0:
                nazwa = payroll_invoice_service_name(prefix, klucz, row.get("opis"))
                result.append(pos(nazwa, ilosc, cena))
        return result

    def generate_invoice_positions(self, firma_id: int, miesiac: str) -> List[Dict[str, Any]]:
        company = self._get_company(firma_id)
        if not company:
            return []
        vat_rate = self._accounting_vat()
        vat_mult = 1 + vat_rate / 100

        extra = self._get_extra_services(firma_id, miesiac)

        pozycje: List[Dict[str, Any]] = []

        glowny = company.get("glowny_cennik")
        pricing = self._get_main_pricing(glowny) if glowny else None

        zdrowotna_val = 0.0
        wliczona = bool(company.get("wliczac_zdrowotna", 0))
        from app.db.dao_companies import count_zdrowotna_units
        zdrowotna_sztuk = count_zdrowotna_units(firma_id)
        if pricing:
            zdrowotna_val = self._to_float(company.get("zdrowotna", 0.0)) or \
                self._to_float(pricing.get("zdrowotna", 0.0))

        # ---------------- Usługa księgowa ----------------
        # Zakres fakturowania wynika z wypełnionych cenników: księgowość (cennik/stała kwota),
        # kadry (cennik/stała kwota); usługi dodatkowe są fakturowane zawsze.
        fakt_on = int(company.get("fakturowac") or 0) == 1
        ks_on = fakt_on
        kd_on = fakt_on
        stala_ks = self._to_float(company.get("stala_kwota_ksiegowosc"))
        stala_kd = self._to_float(company.get("stala_kwota_kadry"))
        if ks_on and stala_ks > 0:
            pozycje.append({
                "nazwa": "Usługa księgowa",
                "ilosc": 1,
                "jednostka": "mc",
                "cena_netto": stala_ks, "netto": float(money(decimal_value(stala_ks))),
                "vat": vat_rate,
                "brutto": round(stala_ks * vat_mult, 2),
                "kategoria": "księgowość",
                "generated": True
            })
            ks_full = False
        else:
            ks_full = ks_on and bool(pricing)

        if ks_full:
            netto = self._to_float(company.get("cena_netto_ksiegowosc", 0.0)) or \
                self._to_float(pricing.get("cena_netto_ksiegowosc", 0.0))
            brutto = round(netto * vat_mult, 2)
            # Wliczona zdrowotna jest już częścią uzgodnionej ceny, bez dopłaty.
            pozycje.append({
                "nazwa": "Usługa księgowa",
                "ilosc": 1,
                "jednostka": "mc",
                "netto": netto,
                "vat": vat_rate,
                "brutto": brutto,
                "kategoria": "księgowość",
                "generated": True
            })

        # ---------------- Dokumenty ponad limit ----------------
        if ks_full:
            ilosc_dok = self._get_document_count_for_invoice(firma_id, miesiac, 0)
            limit = int(company.get("limit_dokumentow") or 0)
            if ilosc_dok > limit:
                ponad = ilosc_dok - limit
                cena = self._to_float(company.get("cena_ponad_limit", 0.0)) or \
                    self._to_float(pricing.get("cena_za_dokument_ponad_limit", 0.0))
                netto = float(money(decimal_value(ponad) * decimal_value(cena)))
                brutto = round(netto * vat_mult, 2)
                if ilosc_dok == 1:
                    documents = "dokument"
                elif ilosc_dok % 10 in (2, 3, 4) and ilosc_dok % 100 not in (12, 13, 14):
                    documents = "dokumenty"
                else:
                    documents = "dokumentów"
                document_period = _invoice_period_label(previous_month(miesiac))
                pozycje.append({
                    "nazwa": f"Cena ponad limit dokumentów {limit} szt. {document_period}, {ilosc_dok} {documents}",
                    "ilosc": ponad,
                    "jednostka": "szt.",
                    "netto": netto,
                    "vat": vat_rate,
                    "brutto": brutto,
                    "kategoria": "księgowość",
                    "generated": True
                })

        # ---------------- Zdrowotna ----------------
        if ks_full and not wliczona:
            if zdrowotna_val > 0:
                sztuk = zdrowotna_sztuk
                pozycje.append({
                    "nazwa": "Zdrowotna",
                    "ilosc": sztuk,
                    "jednostka": "szt.",
                    "cena_netto": zdrowotna_val, "netto": float(money(decimal_value(zdrowotna_val) * sztuk)),
                    "vat": vat_rate,
                    "brutto": round(zdrowotna_val * sztuk * vat_mult, 2),
                    "kategoria": "księgowość",
                    "generated": True
                })

        # ---------------- Kadry ----------------
        if kd_on:
            payroll_period = _invoice_period_label(miesiac)
            payroll_company = company if stala_kd > 0 else {**company, **get_month_contracts(firma_id, miesiac)}
            for position in self._kadry_positions(payroll_company, stala_kd):
                pozycje.append({**position, "nazwa": f"{position['nazwa']} {payroll_period}"})

        # ---------------- Usługi dodatkowe (zawsze) ----------------
        for u in extra:
            ilosc = float(u.get("ilosc") or 0)
            if ilosc <= 0:
                continue
            cena_netto = self._to_float(u.get("cena_netto", 0.0))
            pozycje.append({
                "nazwa": u.get("nazwa"),
                "ilosc": ilosc,
                "jednostka": u.get("jednostka") or "szt.",
                "cena_netto": cena_netto,
                "vat": u.get("stawka_vat") or "0",
                "kategoria": u.get("kategoria"),
                "usluga_id": u.get("usluga_id"),
                "extra_service_row_id": u.get("extra_service_row_id"),
                "generated": True
            })

        return [normalize_position(p) for p in pozycje]

    def _merge_positions(
            self,
            existing_positions: List[Dict[str, Any]],
            generated_positions: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Odtwarza pozycje automatyczne i zachowuje ręczne bez dublowania usług.

        Usługi z ewidencji dodatkowej mogą być już widoczne jako ręcznie dodana
        pozycja na fakturze. Zastępujemy wówczas tę kopię wersją z ewidencji.
        """
        from collections import Counter

        generated = []
        for position in generated_positions:
            item = dict(position)
            item.setdefault("generated", True)
            generated.append(item)

        def signature(position):
            service_id = position.get("usluga_id")
            if not service_id:
                return None
            try:
                return (
                    int(service_id),
                    round(float(position.get("ilosc") or 0), 2),
                    round(self._to_float(position.get("netto")), 2),
                )
            except (ValueError, TypeError):
                return None

        generated_services = Counter(
            sig for position in generated
            if position.get("extra_service_row_id")
            for sig in [signature(position)] if sig is not None
        )
        generated_row_ids = {
            position["extra_service_row_id"]
            for position in generated if position.get("extra_service_row_id")
        }
        retained = []
        for position in existing_positions or []:
            if position.get("generated"):
                # Zastąpione aktualnymi cennikami i ewidencją usług.
                continue
            if position.get("extra_service_row_id") in generated_row_ids:
                sig = signature(position)
                if sig is not None and generated_services[sig] > 0:
                    generated_services[sig] -= 1
                continue
            sig = signature(position)
            if sig is not None and generated_services[sig] > 0:
                generated_services[sig] -= 1
                continue
            retained.append(dict(position))
        return retained + generated

    def _get_archived_manual_positions(self, firma_id: int, miesiac: str) -> List[Dict[str, Any]]:
        """Odtwarza ręczne pozycje ostatniej wycofanej faktury automatycznej.

        Wpisy katalogowych usług dodatkowych (usluga_id) są już przechowywane
        w osobnej ewidencji, dlatego nie wolno ich wczytywać drugi raz.
        """
        conn = get_conn()
        try:
            row = conn.execute(
                """
                SELECT pozycje_json FROM faktury_archiwum
                WHERE firma_id = %s AND miesiac = %s AND restore_manual = 1
                ORDER BY id DESC LIMIT 1
                """, (firma_id, miesiac),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return []
        try:
            positions = json.loads(row["pozycje_json"] or "[]")
        except (TypeError, ValueError):
            return []
        if not isinstance(positions, list):
            return []
        return [
            dict(p, generated=False)
            for p in positions
            if isinstance(p, dict) and not p.get("generated")
               and not p.get("usluga_id") and (p.get("nazwa") or p.get("opis"))
        ]

    # ---------------- SAVE SINGLE ----------------
    def generate_and_save_invoice(self, firma_id: int, miesiac: str) -> Dict[str, Any]:
        existing = get_invoice_for_company_month(firma_id, miesiac)
        if existing and existing.get("eksportowana"):
            return generate_extra_services_invoice(firma_id, miesiac)
        generated_positions = self.generate_invoice_positions(firma_id, miesiac)
        if not existing:
            generated_positions.extend(self._get_archived_manual_positions(firma_id, miesiac))
        if not existing and not generated_positions:
            return {"id": None, "created": False, "skipped": True, "firma_id": firma_id,
                    "miesiac": miesiac, "pozycje": [], "kwota_netto": 0.0, "kwota_brutto": 0.0}
        if existing:
            try:
                existing_positions = json.loads(existing.get("pozycje_json") or "[]")
            except Exception:
                existing_positions = []

            merged = self._merge_positions(existing_positions, generated_positions)

            kwota_netto, kwota_brutto = totals(merged)

            invoice_id = create_or_update_invoice(
                firma_id=firma_id,
                miesiac=miesiac,
                pozycje=merged,
                kwota_netto=kwota_netto,
                kwota_brutto=kwota_brutto,
                existing_invoice_id=existing["id"], expected_revision=existing.get("revision")
            )

            return {
                "id": invoice_id,
                "created": False,
                "firma_id": firma_id,
                "miesiac": miesiac,
                "pozycje": merged,
                "kwota_netto": kwota_netto,
                "kwota_brutto": kwota_brutto
            }
        else:
            for p in generated_positions:
                p.setdefault("generated", True)

            kwota_netto, kwota_brutto = totals(generated_positions)

            invoice_id = create_or_update_invoice(
                firma_id=firma_id,
                miesiac=miesiac,
                pozycje=generated_positions,
                kwota_netto=kwota_netto,
                kwota_brutto=kwota_brutto,
                existing_invoice_id=None
            )

            return {
                "id": invoice_id,
                "created": True,
                "firma_id": firma_id,
                "miesiac": miesiac,
                "pozycje": generated_positions,
                "kwota_netto": kwota_netto,
                "kwota_brutto": kwota_brutto
            }

    # ---------------- SAVE MONTH ----------------
    @scoped
    def generate_and_save_invoices_for_month(
        self, miesiac: str, only_active: bool = True,
        progress: Optional[Callable[[int, int, str], None]] = None,
        *, firma_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not miesiac:
            return {"processed": 0, "created": 0, "updated": 0, "errors": ["Brak miesiąca."]}

        conditions = []
        params = ()
        if only_active:
            conditions.append("(f.status = 'Aktywne' OR f.status IS NULL)")
        if firma_id is not None:
            conditions.append("f.id = %s")
            params = (firma_id,)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        query = f"SELECT f.*, {company_label_sql('f')} AS nazwa_wyswietlana FROM firmy f"
        with get_conn() as conn:
            rows = conn.execute(query + where, params).fetchall()
            # Read shared pricing once for this batch, with no cache across jobs.
            pricing = conn.execute('SELECT * FROM cenniki').fetchall() if rows else []
            payroll = conn.execute('SELECT klucz, COALESCE(cena_netto_kadry,cena) AS cena_netto_kadry, opis FROM cenniki_kadry').fetchall() if rows else []
        for company in rows:
            prime_cached(self._get_company, dict(company), company['id'])
        for entry in pricing:
            prime_cached(self._get_main_pricing, dict(entry), entry['klucz'])
        for entry in payroll:
            prime_cached(self._get_payroll_pricing, dict(entry), entry['klucz'])

        processed = 0
        created = 0
        updated = 0
        skipped = 0
        skipped_details: List[str] = []
        errors: List[str] = []

        for index, r in enumerate(rows, 1):
            fid = r["id"]
            if progress:
                progress(index, len(rows), company_display_name(r) or str(fid))

            try:
                company = self._get_company(fid)
                if not company:
                    continue

                existing_issued = get_invoice_for_company_month(fid, miesiac)
                if existing_issued and existing_issued.get("eksportowana"):
                    result = self.generate_and_save_invoice(fid, miesiac)
                    if result.get("skipped"):
                        skipped += 1
                        skipped_details.append(self._skip_description(fid, miesiac))
                    else:
                        processed += 1
                        created += int(bool(result.get("created")))
                        updated += int(not result.get("created"))
                    continue

                fakturowac_flag = bool(company.get("fakturowac", 0))

                if fakturowac_flag:
                    # pełna faktura
                    result = self.generate_and_save_invoice(fid, miesiac)
                    if result.get("skipped"):
                        skipped += 1
                        skipped_details.append(self._skip_description(fid, miesiac))
                        continue
                    processed += 1
                    if result.get("created"):
                        created += 1
                    else:
                        updated += 1

                else:
                    # tylko dodatkowe usługi + praca stoper
                    all_generated = self.generate_invoice_positions(fid, miesiac)

                    filtered = []
                    for p in all_generated:
                        name = (p.get("nazwa") or "").lower()
                        cat = (p.get("kategoria") or "").lower()

                        if cat == "księgowość" and name in (
                            "usługa księgowa",
                            "zdrowotna",
                            "dokumenty ponad limit",
                            "praca księgowa"
                        ):
                            continue

                        filtered.append(p)

                    existing = get_invoice_for_company_month(fid, miesiac)
                    if not existing:
                        filtered.extend(self._get_archived_manual_positions(fid, miesiac))
                    if not filtered:
                        processed += 1
                        continue

                    if existing:
                        try:
                            existing_positions = json.loads(existing.get("pozycje_json") or "[]")
                        except Exception:
                            existing_positions = []

                        merged = self._merge_positions(existing_positions, filtered)
                        kw_net, kw_br = totals(merged)

                        invoice_id = create_or_update_invoice(
                            firma_id=fid,
                            miesiac=miesiac,
                            pozycje=merged,
                            kwota_netto=kw_net,
                            kwota_brutto=kw_br,
                            existing_invoice_id=existing["id"], expected_revision=existing.get("revision")
                        )

                        processed += 1
                        updated += 1

                    else:
                        for p in filtered:
                            p.setdefault("generated", True)
                        kw_net, kw_br = totals(filtered)

                        invoice_id = create_or_update_invoice(
                            firma_id=fid,
                            miesiac=miesiac,
                            pozycje=filtered,
                            kwota_netto=kw_net,
                            kwota_brutto=kw_br,
                            existing_invoice_id=None
                        )

                        processed += 1
                        created += 1

            except InvoiceLockedError:
                skipped += 1
                skipped_details.append(self._skip_description(fid, miesiac))
            except Exception as e:
                logger.exception("Błąd generowania faktury dla firmy %s (%s)", fid, miesiac)
                errors.append(f"Firma {fid}: {e}")

        return {
            "processed": processed,
            "created": created,
            "updated": updated,
            "skipped": skipped,
            "skipped_details": skipped_details,
            "errors": errors
        }

    def _skip_description(self, firma_id: int, miesiac: str, reason: Optional[str] = None) -> str:
        company = self._get_company(firma_id) or {}
        name = company_display_name(company) or f"Firma {firma_id}"
        if reason:
            return f"{name} - {reason}"
        try:
            existing = get_invoice_for_company_month(firma_id, miesiac) or {}
        except Exception:
            existing = {}
        if not existing:
            return f"{name} - brak pozycji do zafakturowania"
        numer = existing.get("numer")
        suffix = f" ({numer})" if numer else ""
        hint = "brak nowych wykonanych czynności dodatkowych do zafakturowania"
        if not company.get("fakturowac", 0):
            return f"{name} - płatność z góry za rok{suffix}; {hint}"
        return f"{name} - faktura już wystawiona{suffix}; {hint}"

    # ---------------- ADD SINGLE POSITION ----------------
    def add_single_position_to_invoice(self, firma_id: int, miesiac: str, position: Dict[str, Any], mark_generated: bool = True) -> Dict[str, Any]:
        existing = get_invoice_for_company_month(firma_id, miesiac)

        pos = dict(position)
        pos.setdefault("generated", bool(mark_generated))

        if existing:
            try:
                existing_positions = json.loads(existing.get("pozycje_json") or "[]")
            except Exception:
                existing_positions = []

            merged = self._merge_positions(existing_positions, [pos])
            kw_net, kw_br = totals(merged)

            invoice_id = create_or_update_invoice(
                firma_id=firma_id,
                miesiac=miesiac,
                pozycje=merged,
                kwota_netto=kw_net,
                kwota_brutto=kw_br,
                existing_invoice_id=existing["id"], expected_revision=existing.get("revision"))
