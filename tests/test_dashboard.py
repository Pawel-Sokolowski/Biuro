import unittest
from datetime import date
from unittest.mock import Mock, patch

from app.db.dao_calendar import save_event
from app.db.dao_dashboard import format_duration, get_dashboard_data
from app.db.dao_monthly import save_month_status
from app.db.dao_conn import get_conn
from app.db.dao_tasks import save_task
from tests.base import DbTestCase, QT_APP

TODAY = date(2026, 3, 10)


@unittest.skipUnless(QT_APP, 'Requires Qt')
class DashboardPageTests(unittest.TestCase):
    def test_reports_dashboard_read_failure_instead_of_showing_zero_counts(self):
        from app.dashboard.dashboard_ui import DashboardPage

        with patch('app.dashboard.dashboard_ui.allowed_tabs', return_value=[]), \
             patch('app.dashboard.dashboard_ui.is_administrator', return_value=False):
            page = DashboardPage(42, defer_load=True)
        self.addCleanup(page.close)
        with patch('app.dashboard.dashboard_ui.client', return_value=Mock(server_features=set())), \
             patch.object(page._refresh_jobs, 'submit') as submit:
            page.refresh_async()
            submit.call_args.args[2](RuntimeError('Testowy błąd połączenia'))
        self.assertIn('Zaktualizuj usługę Biuro', page.load_status.text())
        self.assertTrue(all(label.text() == '—' for label in page.cards.values()))


class DashboardDataTests(DbTestCase):
    def test_company_with_different_stages_is_subtracted_from_missing_once(self):
        progressed = self.make_company("Z dwoma etapami")
        same_stage = self.make_company("Z tym samym etapem")
        archived = self.make_company("Archiwalna", status="Archiwalne")
        untouched = self.make_company("Bez etapów")
        save_month_status(progressed, "2026-02", {"etap": "Zaksięgowane", "etap_kadry": "Wysłane wyniki"})
        save_month_status(same_stage, "2026-02", {"etap": "Wysłane wyniki", "etap_kadry": "Wysłane wyniki"})
        save_month_status(archived, "2026-02", {"etap": "Wysłane wyniki", "dokumenty_dostarczone": 1})
        save_month_status(untouched, "2026-02", {"etap": "Brak", "etap_kadry": "Brak"})

        data = get_dashboard_data(1, today=TODAY)
        self.assertEqual(data["etapy"]["Brak"], data["firmy_aktywne"] - 2)
        self.assertEqual(data["etapy"]["Zaksięgowane"], 1)
        self.assertEqual(data["etapy"]["Wysłane wyniki"], 2)
        self.assertEqual(data["wyslane_wyniki"], 2)
        self.assertEqual(data["dokumenty_dostarczone"], 1)

    def test_counts_reflect_database(self):
        emp = self.make_employee()
        other = self.make_employee("o@x.pl", "Olga", "Inna")
        firma = self.make_company("Alfa")
        from app.db.dao_companies import assign_employee_to_company
        assign_employee_to_company(emp, firma)
        self.make_company("Beta")

        save_task("Moje 1", firma_id=firma, pracownik_id=emp, created_by=emp, actor_id=emp, termin="2026-03-01")
        save_task("Moje 2", firma_id=firma, pracownik_id=emp, created_by=emp, actor_id=emp, termin="2026-03-20")
        save_task("Cudze", pracownik_id=other, created_by=1, actor_id=1)
        save_task("Skończone", status="Zakończone", pracownik_id=emp, created_by=emp, actor_id=emp)

        save_month_status(firma, "2026-02", {"etap": "Zatwierdzone", "dokumenty_dostarczone": 1})

        data = get_dashboard_data(emp, today=TODAY)
        self.assertGreaterEqual(data["firmy_aktywne"], 2)
        self.assertEqual(data["zadania_otwarte"], 2)
        self.assertEqual(data["zadania_zalegle"], 1)
        self.assertEqual(data["dokumenty_dostarczone"], 1)
        self.assertEqual(data["dokumenty_brak"], data["firmy_aktywne"] - 1)
        self.assertEqual(data["etapy"]["Zatwierdzone"], 1)
        self.assertEqual(sum(data["etapy"].values()), data["firmy_aktywne"])
        self.assertEqual([t["tytul"] for t in data["zadania"]], ["Moje 1", "Moje 2"])
        self.assertNotIn("Alfa", [c["nazwa"] for c in data["brak_dokumentow"]])
        self.assertIn("Beta", [c["nazwa"] for c in data["brak_dokumentow"]])

    def test_unread_mail_excludes_other_employees_and_system_accounts(self):
        from app.email.email_storage import save_folder
        employee = self.make_employee()
        with get_conn() as conn:
            conn.execute("""INSERT INTO konta_email (id, email, systemowe) VALUES
                (1, 'mine@example.org', 0), (2, 'other@example.org', 0), (3, 'system@example.org', 1)""")
            conn.execute("""INSERT INTO pracownik_konto_email (pracownik_id, konto_id)
                            VALUES (%s, 1), (1, 2), (%s, 3)""", (employee, employee))
        for account in (1, 2, 3):
            folder = save_folder(account, "INBOX", "INBOX", ".", "")
            with get_conn() as conn:
                conn.execute("""INSERT INTO wiadomosci_email (konto_id, folder_id, uid, przeczytana, usunieta)
                                VALUES (%s, %s, '1', 0, 0)""", (account, folder))
        self.assertEqual(get_dashboard_data(employee, today=TODAY)["maile_nieprzeczytane"], 1)

    def test_events_in_next_seven_days(self):
        emp = self.make_employee()
        save_event(emp, {"tytul": "Za 2 dni", "start": "2026-03-12T10:00", "koniec": "2026-03-12T11:00"})
        save_event(emp, {"tytul": "Za miesiąc", "start": "2026-04-12T10:00", "koniec": "2026-04-12T11:00"})
        data = get_dashboard_data(emp, today=TODAY)
        self.assertEqual([e["tytul"] for e in data["wydarzenia"]], ["Za 2 dni"])

    def test_missing_documents_list_includes_all_and_excludes_delivered(self):
        emp = self.make_employee()
        delivered_company = self.make_company("Dostarczone")
        missing_companies = [
            self.make_company(f"Brak {index:02}") for index in range(12)
        ]
        save_month_status(delivered_company, "2026-02", {"dokumenty_dostarczone": 1})

        data = get_dashboard_data(emp, today=TODAY)
        missing_names = {company["nazwa"] for company in data["brak_dokumentow"]}

        self.assertTrue(
            {f"Brak {index:02}" for index in range(12)}.issubset(missing_names)
        )
        self.assertGreater(len(missing_names), 10)
        self.assertNotIn("Dostarczone", missing_names)

    def test_timer_seconds_and_sessions_today(self):
        emp = self.make_employee()
        firma = self.make_company()
        conn = get_conn()
        conn.execute(
            "INSERT INTO czasomierze (firma_id, pracownik_id, miesiac, typ, rozpoczecie, zakonczenie, sekundy) "
            "VALUES (%s, %s, '2026-02', 'ksiegowosc', '2026-03-01 08:00', '2026-03-01 09:00', 3600)",
            (firma, emp),
        )
        conn.execute(
            "INSERT INTO czasomierze (firma_id, pracownik_id, miesiac, typ, rozpoczecie, zakonczenie, sekundy) "
            "VALUES (%s, %s, '2026-03', 'ksiegowosc', '2026-03-10 08:00', '2026-03-10 08:30', 1800)",
            (firma, emp),
        )
        conn.execute(
            "INSERT INTO czasomierze (firma_id, pracownik_id, miesiac, typ, rozpoczecie, zakonczenie, sekundy) "
            "VALUES (%s, %s, '2026-03', 'ksiegowosc', '2026-04-01 08:00', '2026-04-01 08:30', 1800)",
            (firma, emp),
        )
        conn.commit()
        conn.close()
        data = get_dashboard_data(emp, today=TODAY)
        self.assertEqual(data["sekundy_miesiac"], 5400)
        self.assertEqual(data["sesje_dzisiaj"], 1)

    def test_format_duration(self):
        self.assertEqual(format_duration(3660), "1 h 01 min")
        self.assertEqual(format_duration(0), "0 h 00 min")

    def test_document_dates_select_the_previous_month_at_year_boundary(self):
        emp = self.make_employee()
        firma = self.make_company()
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO dokumenty (firma_id, data_wyst) SELECT %s, unnest(%s::date[])",
                (firma, ["2025-12-01", "2025-12-31", "2026-01-01", None]),
            )
        data = get_dashboard_data(emp, today=date(2026, 1, 1))
        self.assertEqual(data["dokumenty_miesiac"], 2)

    def test_document_range_also_reads_old_text_dates(self):
        emp = self.make_employee()
        firma = self.make_company()
        with get_conn() as conn:
            conn.execute('ALTER TABLE dokumenty ALTER COLUMN data_wyst TYPE TEXT USING data_wyst::text')
            conn.execute("INSERT INTO dokumenty (firma_id, data_wyst) "
                         "VALUES (%s, '2026-02-01'), (%s, '2026-03-01')", (firma, firma))
        self.assertEqual(get_dashboard_data(emp, today=TODAY)['dokumenty_miesiac'], 1)


if __name__ == "__main__":
    unittest.main()
