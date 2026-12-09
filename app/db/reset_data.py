"""Usuwanie danych firm (klienci, cenniki, faktury, dokumenty, statusy, importy raportów).

Zostają: pracownicy, role, konta e-mail i wiadomości, ustawienia, czat, zadania, kalendarz, urzędy skarbowe, logi.
"""
from app.remote.boundary import endpoint as office_endpoint
from typing import Dict

from app.db.dao_conn import get_conn

# kolejność: tabele zależne przed firmami
TABLES = [
    "import_czas_pracy",
    "import_faktury_pozycje",
    "import_history",
    "checking_requests",
    "enova_stage_requests",
    "company_checking_snapshots",
    "platnik_approved_links",
    "kadry_umowy_miesieczne",
    "statusy_miesieczne",
    "czasomierze",
    "dokumenty_attachments",
    "dokumenty",
    "faktury_uslugi_dodatkowe",
    "faktury_platnosci",
    "bank_transakcje",
    "faktury_pozycje",
    "faktury",
    "owner_year_declarations",
    "year_end_snapshots",
    "year_end_snapshot_years",
    "zakonczenie_roku",
    "faktury_archiwum",
    "faktury_kosz",
    "uslugi_dodatkowe_firma",
    "uslugi_dodatkowe",
    "rozliczenia_saldeo",
    "company_notes",
    "company_contacts",
    "company_vehicles",
    "company_premises",
    "company_depreciation",
    "pelnomocnictwa",
    "udzialowcy",
    "pracownik_firma",
    "firma_cennik_preference",
    "kontrahenci",
    "firmy",
    "cenniki",
    "cenniki_kadry",
]


def _existing_tables(conn):
    existing = {
        r[0] for r in conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"
        ).fetchall()
    }
    return [t for t in TABLES if t in existing]


@office_endpoint('app.db.reset_data.count_company_data')
def count_company_data() -> Dict[str, int]:
    conn = get_conn()
    try:
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in _existing_tables(conn)}
    finally:
        conn.close()


@office_endpoint('app.db.reset_data.delete_company_data')
def delete_company_data() -> None:
    conn = get_conn()
    try:
        # This explicit whole-dataset reset is separate from invoice cancellation.
        conn.execute("ALTER TABLE faktury DISABLE TRIGGER protect_issued_invoice")
        for t in _existing_tables(conn):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("ALTER TABLE faktury ENABLE TRIGGER protect_issued_invoice")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
