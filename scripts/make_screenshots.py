"""Generate documentation screenshots from an isolated PostgreSQL demo schema.

Use a test DB_URL and a temporary BIO_ENCRYPTION_KEY.
Run python scripts/make_screenshots.py, optionally followed by image names.
"""
import argparse
from contextlib import ExitStack
from datetime import date, datetime, timedelta
from decimal import Decimal
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

from PyQt6.QtCore import QCoreApplication, QEvent, QSettings
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QLabel, QMessageBox, QTabWidget

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_OPENGL", "software")

from app.companies.accounting_records import remember_register_company, save_record  # noqa: E402
from app.companies.vehicle_records import save_vehicle  # noqa: E402
from app.config import get_schema  # noqa: E402
from app.db.checking_storage import save_snapshot  # noqa: E402
from app.db.dao_calendar import save_event  # noqa: E402
from app.db.dao_companies import assign_employee_to_company, save_company  # noqa: E402
from app.db.dao_conn import get_conn  # noqa: E402
from app.db.dao_invoices import create_or_update_invoice, mark_exported  # noqa: E402
from app.db.dao_monthly import save_month_contracts, save_month_status  # noqa: E402
from app.db.dao_notes import save_company_note  # noqa: E402
from app.db.dao_payments import record_manual_payment  # noqa: E402
from app.db.dao_tasks import save_task  # noqa: E402
from app.db.dao_year_end import save_declaration  # noqa: E402
from app.db.schema import init_db  # noqa: E402
from app.main_ui import OfficeManagerApp  # noqa: E402
from app.security.bootstrap import create_initial_admin  # noqa: E402
from app.utils.background import _pool, _write_pool, metadata_pool  # noqa: E402
from app.utils.months import previous_month  # noqa: E402
from tests.base import QT_APP, create_test_schema, drop_test_schema  # noqa: E402

OUT = ROOT / "docs" / "screenshots"
PAGES = {
    "pulpit": "Pulpit",
    "widok-miesieczny": "Księgowość",
    "sprawdzanie": "Księgowość",
    "kadry": "Kadry",
    "klienci": "Klienci",
    "kartoteki": "Klienci",
    "faktury": "Faktury",
    "raporty": "Raporty",
    "zadania": "Zadania",
    "kalendarz": "Kalendarz",
    "ustawienia": "Ustawienia",
    "zakonczenie-roku": "Księgowość",
}
COMPANIES = (
    ("Atlas Studio", "5-S", "Szczecin", "Podatek liniowy", 86, True, "Brak", "Wyjaśnić koszt leasingu"),
    ("Brzoza Projekt", "7-K", "Poznań", "Księgi rachunkowe", 128, True, "Brak", "Komplet dokumentów z Saldeo"),
    ("Cis Pracownia", "5-G", "Gdańsk", "Ryczałt ewidencjonowany", 42, False, "Brak", "Oczekujemy na wyciąg bankowy"),
    ("Delta Usługi", "1-W", "Wrocław", "Podatek liniowy", 65, True, "Zaksięgowane", "Sprawdzić rozliczenie VAT"),
    ("Forma i Las", "2-P", "Gdynia", "Skala podatkowa", 37, False, "Brak", "Kontakt w sprawie dokumentów"),
    ("Kreska Studio", "8-K", "Kraków", "Księgi rachunkowe", 104, True, "Wysłane wyniki", "Rozliczenie wysłane"),
    ("Latarnia Handel", "9-Z", "Łódź", "Księgi rachunkowe", 155, True, "Brak", "Porównać obroty z poprzednim miesiącem"),
    ("Pracownia Most", "3-M", "Lublin", "Podatek liniowy", 52, True, "Brak", "Dokumenty zaakceptowane"),
)


def seed_demo(actor_id, month):
    today = date.today()
    company_ids = []
    for index, (name, number, city, form, count, delivered, stage, note) in enumerate(COMPANIES):
        company = save_company({
            "nazwa": name, "numer_klienta": number, "miasto": city, "forma_opodatkowania": form,
            "ksiegowa_id": actor_id, "kadrowa_id": actor_id,
            "vat_status": "czynny" if index % 3 != 2 else "zwolniony",
            "vat_ue_status": "czynny" if index % 3 == 0 else "zwolniony",
        })
        company_ids.append(company)
        assign_employee_to_company(actor_id, company)
        save_month_status(company, month, {
            "etap": stage, "etap_kadry": "Wysłane wyniki" if index == 5 else "Brak",
            "dokumenty_dostarczone": int(delivered), "data_dostarczenia": f"{today:%Y-%m}-{index + 2:02d}",
            "ilosc_dok": count, "_manual_document_count": True,
        })
        save_month_contracts(company, month, index + 1, index % 3, index % 2)
        save_company_note(company, note, actor_id)
        if index < 6:
            rate = 420 + 100 * index
            invoice = create_or_update_invoice(company, month, [
                {"nazwa": "Obsługa księgowa", "ilosc": 1, "cena_netto": rate, "vat": 23},
            ], rate, rate * 1.23)
            mark_exported([invoice], actor_id)
            if index < 2:
                record_manual_payment(invoice, today.isoformat(), Decimal(rate) * Decimal("1.23"), actor_id)

    for index, subject in enumerate(("Sprawdzić VAT i UPO", "Potwierdzić komplet dokumentów", "Uzgodnić faktury z wyciągiem")):
        due = (today + timedelta(days=index)).isoformat()
        save_task(subject, termin=due, firma_id=company_ids[index], pracownik_id=actor_id, actor_id=actor_id)
        start = datetime.combine(today + timedelta(days=index), datetime.min.time()).replace(hour=10 + index)
        save_event(actor_id, {"tytul": subject, "start": start.isoformat(sep=" "),
                              "koniec": (start + timedelta(hours=1)).isoformat(sep=" ")})

    with get_conn() as conn:
        for index, company in enumerate(company_ids):
            save_snapshot(conn, "enova_checking", company, month, {
                "documents": {"accounting": {"SPR": 12 + index, "ZP": 26 + 2 * index, "DW": index}},
                "accounting_details": {"sales_purchases": [12 + index, 26 + 2 * index]},
            })
            conn.execute("""
                INSERT INTO dokumenty(firma_id, numer, data_wyst)
                SELECT %s, 'DEMO/' || n, %s FROM generate_series(1, %s) AS n
            """, (company, f"{month}-12", COMPANIES[index][4]))

    company = company_ids[0]
    remember_register_company(actor_id, company)
    save_record(actor_id, company, "depreciation", {
        "name": "Stacja robocza", "inventory_number": "ST/008", "start_date": "2025-03-01",
        "annual_rate": "30", "deductible_percent": "100", "remaining_amount": "4200.00", "method": "Liniowa",
    })
    save_record(actor_id, company, "depreciation", {
        "name": "Urządzenie wielofunkcyjne", "inventory_number": "ST/012", "start_date": "2025-11-01",
        "annual_rate": "14", "deductible_percent": "100", "remaining_amount": "2100.00", "method": "Liniowa",
    })
    save_vehicle(actor_id, company, {
        "registration": "DEMO-01", "vin": "WDEMA000000000001", "vat_percent": "50",
        "cost_percent": "75", "notes": "Użytek mieszany",
    })
    save_record(actor_id, company, "premises", {
        "name": "Pracownia", "address": "ul. Przykładowa 8", "area_m2": "42", "cost_share": "60",
        "notes": "Udział według umowy",
    })
    save_declaration(actor_id, company_ids[2], 2025, "PIT-28", filed=True, filed_date="2026-02-10",
                     amount=1250.0, upo="UPO-DEMO-0001")


def wait_for_reads():
    pools = (_pool, metadata_pool, _write_pool)
    until = monotonic() + 8
    while monotonic() < until:
        QTest.qWait(20)
        if not any(pool.activeThreadCount() for pool in pools):
            QTest.qWait(50)
            if not any(pool.activeThreadCount() for pool in pools):
                return
    raise RuntimeError("Widok nie zakończył wczytywania danych.")


def capture(win, name, month):
    if not win.workspace_tabs.select_view(PAGES[name]):
        raise RuntimeError(f"Brak dostępu do modułu {PAGES[name]}.")
    if PAGES[name] in {"Księgowość", "Kadry"}:
        department = win.page_kadry if name == "kadry" else win.page_ksiegowosc
        department.tabs.setCurrentIndex(int(name == "sprawdzanie"))
        if name == "sprawdzanie":
            department.checking_page.month.setCurrentText(month)
            department.checking_page.refresh_async()
        else:
            win.page_monthly.month_combo.setCurrentText("2025" if name == "zakonczenie-roku" else month)
            win.page_monthly._on_filters_changed()
    if PAGES[name] == "Klienci":
        win.page_companies.findChild(QTabWidget).setCurrentIndex(int(name == "kartoteki"))
    if name == "faktury":
        win.page_faktury.month_button.setCurrentText(month)
        win.page_faktury.refresh_async()
    win._update_header_timer()
    wait_for_reads()
    save_image(win, name)


def save_image(win, name):
    if not win.grab().save(str(OUT / f"{name}.png")):
        raise OSError(f"Nie udało się zapisać obrazu {name}.png.")
    print("Zapisano", name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("views", nargs="*", help="Nazwy widoków, np. pulpit kartoteki faktury")
    args = parser.parse_args()
    if unknown := set(args.views).difference(PAGES):
        parser.error(f"Nieznane widoki: {', '.join(sorted(unknown))}")

    OUT.mkdir(parents=True, exist_ok=True)
    previous = get_schema()
    schema = create_test_schema()
    try:
        init_db()
        admin = create_initial_admin("demo@example.test", "Admin12345", "Anna", "Demo")
        month = previous_month(date.today().strftime("%Y-%m"))
        seed_demo(admin, month)
        with TemporaryDirectory(prefix="biuro-screenshots-") as preferences, ExitStack() as patches:
            QSettings.setDefaultFormat(QSettings.Format.IniFormat)
            QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, preferences)
            settings = QSettings("Biuro", "OfficeManager")
            settings.setValue(f"users/{admin}/appearance/mode", "dark")
            settings.setValue(f"users/{admin}/appearance/accent", "#7c3aed")
            for operation in ("warning", "information", "critical", "question"):
                patches.enter_context(patch.object(QMessageBox, operation, return_value=QMessageBox.StandardButton.Yes))
            patches.enter_context(patch.object(OfficeManagerApp, "_start_email_reminders"))
            patches.enter_context(patch.object(OfficeManagerApp, "_start_saldeo_push_watcher"))
            win = OfficeManagerApp(admin)
            win.resize(1600, 800)
            win.show()
            try:
                for name in args.views or PAGES:
                    capture(win, name, month)
                if not args.views:
                    settings_page = win.page_settings
                    win.workspace_tabs.select_view("Ustawienia")
                    for row, factory in enumerate(settings_page._factories):
                        title = settings_page.nav.item(row).text().strip()
                        if factory is None or title == "Logi":
                            continue
                        settings_page.nav.setCurrentRow(row)
                        wait_for_reads()
                        for label in settings_page.stack.currentWidget().findChildren(QLabel):
                            if label.text().startswith("PostgreSQL:"):
                                label.setText("PostgreSQL: localhost:5432/biuro")
                        slug = title.lower().translate(str.maketrans("ąćęłńóśźż –", "acelnoszz--")).replace("--", "-")
                        save_image(win, f"admin-{slug}")
            finally:
                win.close()
                win.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                QT_APP.processEvents()
    finally:
        drop_test_schema(schema, previous)


if __name__ == "__main__":
    main()
