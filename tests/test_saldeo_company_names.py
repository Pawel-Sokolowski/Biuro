import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook

from app.db.dao_conn import get_conn
from app.utils import saldeo_status
from app.utils.saldeo_contractors_import import import_saldeo_company_names
from tests.base import DbTestCase

NIP = "9240000010"


class SaldeoCompanyNamesTests(DbTestCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.firma = self.make_company("Biuro Rachunkowe DEMO sp. z o.o.", nip=NIP,
                                       nazwa_skrocona="DEMO", nazwa_saldeo="0383")

    def _xlsx(self, rows):
        path = Path(self.tmp.name) / "saldeo.xlsx"
        book = Workbook()
        sheet = book.active
        sheet.append(["Nazwa firmy", "Nazwa skrócona", "Login"])
        for row in rows:
            sheet.append(row)
        book.save(path)
        return str(path)

    def _names(self):
        conn = get_conn()
        try:
            return dict(conn.execute(
                "SELECT nazwa_saldeo, nazwa_saldeo_firmy FROM firmy WHERE id = %s", (self.firma,)).fetchone())
        finally:
            conn.close()

    def test_import_matches_company_by_nip_from_login_and_keeps_contractor_name(self):
        result = import_saldeo_company_names(
            self._xlsx([["Biuro Rachunkowe DEMO sp. z o.o.", "DEMOCO", "demo-" + NIP],
                        ["Nieznana", "XYZ", "demo-1234563218"], ["Bez NIP", "ABC", "demo-"]]), 1)
        self.assertEqual((result["updated"], result["missing_company"], result["invalid_login"]), (1, 1, 1))
        self.assertEqual(self._names(), {"nazwa_saldeo": "0383", "nazwa_saldeo_firmy": "DEMOCO"})
        again = import_saldeo_company_names(self._xlsx([["x", "DEMOCO", "demo-" + NIP]]), 1)
        self.assertEqual((again["updated"], again["unchanged"]), (0, 1))

    def test_only_administrator_can_import(self):
        employee = self.make_employee()
        with self.assertRaises(PermissionError):
            import_saldeo_company_names(self._xlsx([["x", "DEMOCO", "demo-" + NIP]]), employee)

    def test_import_rejects_short_names_shared_by_separate_companies(self):
        other_nip = "1111111111"
        other = self.make_company("Drugi klient", nip=other_nip)
        result = import_saldeo_company_names(self._xlsx([
            ["Pierwszy klient", "DEMO Ż.", "demo-" + NIP],
            ["Drugi klient", "demo\u00a0z\u0307.", "demo-" + other_nip],
        ]), 1)
        self.assertEqual((result["updated"], result["ambiguous"]), (0, 2))
        with get_conn() as conn:
            conn.execute("UPDATE firmy SET nazwa_saldeo_firmy=%s WHERE id=%s", ("DEMO Ż.", other))
        result = import_saldeo_company_names(self._xlsx([["x", "demo ż.", "demo-" + NIP]]), 1)
        self.assertEqual((result["updated"], result["ambiguous"]), (0, 1))
        self.assertFalse(self._names()["nazwa_saldeo_firmy"])

    def test_import_does_not_read_ten_digits_from_the_end_of_a_longer_number(self):
        result = import_saldeo_company_names(self._xlsx([["x", "DEMOCO", "demo-0" + NIP]]), 1)
        self.assertEqual((result["updated"], result["invalid_login"]), (0, 1))

    def test_mail_subject_is_matched_by_company_name_not_contractor_name(self):
        import_saldeo_company_names(self._xlsx([["x", "DEMOCO", "demo-" + NIP]]), 1)
        conn = get_conn()
        try:
            account = conn.execute("INSERT INTO konta_email (email) VALUES ('biuro@example.test') RETURNING id").fetchone()["id"]
            folder = conn.execute("INSERT INTO foldery_email (konto_id, server_name) VALUES (%s, 'INBOX') RETURNING id",
                                  (account,)).fetchone()["id"]
            for uid, subject in enumerate((
                    "0383 Rozliczenie wyników firmy, podatków za miesiąc wrzesień 2026",
                    "DEMOCO Rozliczenie wyników firmy, podatków za miesiąc wrzesień 2026"), 1):
                conn.execute("INSERT INTO wiadomosci_email (konto_id, folder_id, uid, temat) "
                             "VALUES (%s, %s, %s, %s)", (account, folder, str(uid), subject))
            conn.commit()
        finally:
            conn.close()
        report = saldeo_status.rescan_saldeo_emails({"2026-09"})
        self.assertEqual((report["matched"], report["unknown_company"]), (1, 1))
        self.assertEqual(saldeo_status.apply_saldeo_emails(), 0)
        with get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM statusy_miesieczne").fetchone()[0], 0)

    def test_one_time_rescan_reports_only_selected_months_without_writing(self):
        import_saldeo_company_names(self._xlsx([["x", "DEMOCO", "demo-" + NIP]]), 1)
        conn = get_conn()
        try:
            account = conn.execute("INSERT INTO konta_email (email) VALUES ('biuro@example.test') RETURNING id").fetchone()["id"]
            folder = conn.execute("INSERT INTO foldery_email (konto_id, server_name) VALUES (%s, 'INBOX') RETURNING id",
                                  (account,)).fetchone()["id"]
            for uid, subject in enumerate((
                    "DEMOCO Rozliczenie wyników firmy, podatków za miesiąc październik 2026",
                    "DEMOCO Rozliczenie ZUS za miesiąc październik 2026",
                    "DEMOCO Rozliczenie ZUS za miesiąc styczeń 2020",
                    "Inna Rozliczenie ZUS za miesiąc październik 2026"), 1):
                conn.execute("INSERT INTO wiadomosci_email (konto_id, folder_id, uid, temat) "
                             "VALUES (%s, %s, %s, %s)", (account, folder, str(uid), subject))
            conn.commit()
        finally:
            conn.close()
        result = saldeo_status.rescan_saldeo_emails({"2026-10"})
        self.assertEqual((result["checked"], result["matched"], result["unknown_company"], result["changed"]),
                         (3, 2, 1, 0))
        with get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM statusy_miesieczne").fetchone()[0], 0)

    def test_poll_leaves_workflow_untouched_even_when_a_cached_subject_matches(self):
        from contextlib import nullcontext
        from unittest.mock import patch
        from app.email import email_sync

        with get_conn() as conn:
            account = conn.execute("INSERT INTO konta_email (email) VALUES ('mail@example.test') RETURNING id").fetchone()[0]
            folder = conn.execute("INSERT INTO foldery_email (konto_id, server_name) VALUES (%s, 'Saldeo') RETURNING id",
                                  (account,)).fetchone()[0]
            conn.execute("INSERT INTO wiadomosci_email(konto_id, folder_id, uid, temat) VALUES (%s, %s, '1', %s)",
                         (account, folder, "DEMOCO — Rozliczenie wyników firmy, podatków i ZUS za miesiąc grudzień 2026 r."))
        with (patch.object(email_sync, "account_sync_lock", side_effect=lambda *a, **k: nullcontext(True)),
              patch.object(email_sync, "_changed_folders", return_value=([], {})),
              patch.object(email_sync, "sync_folder_flags", return_value=0),
              patch.object(email_sync, "sync_and_prefetch") as download,
              patch.object(saldeo_status, "_recent_months", return_value={"2026-12", "2026-11"})):
            self.assertEqual(email_sync.sync_automatic_accounts([{"id": account}]), [])
            with get_conn() as conn:
                self.assertEqual(conn.execute("SELECT saldeo_przetworzona FROM wiadomosci_email").fetchone()[0], 0)
            import_saldeo_company_names(self._xlsx([["x", "DEMOCO", "demo-" + NIP]]), 1)
            self.assertEqual(email_sync.sync_automatic_accounts([{"id": account}]), [])
            download.assert_not_called()
        with get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM statusy_miesieczne").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM enova_stage_requests").fetchone()[0], 0)

    def test_duplicate_saldeo_mapping_does_not_update_an_arbitrary_company(self):
        self.make_company("Drugi klient", nazwa_saldeo_firmy="DEMOCO")
        with get_conn() as conn:
            conn.execute("UPDATE firmy SET nazwa_saldeo_firmy='democo' WHERE id=%s", (self.firma,))
            account = conn.execute("INSERT INTO konta_email (email) VALUES ('mail@example.test') RETURNING id").fetchone()[0]
            folder = conn.execute("INSERT INTO foldery_email(konto_id, server_name) VALUES (%s, 'INBOX') RETURNING id",
                                  (account,)).fetchone()[0]
            conn.execute("INSERT INTO wiadomosci_email(konto_id, folder_id, uid, temat) VALUES (%s, %s, '1', %s)",
                         (account, folder, "DEMOCO Rozliczenie ZUS za miesiąc grudzień 2026"))
        result = saldeo_status.rescan_saldeo_emails({"2026-12"})
        self.assertEqual((result["ambiguous_company"], result["changed"]), (1, 0))

    def test_mail_and_windows_notification_match_the_same_combined_company_name(self):
        from app.utils.saldeo_push import mark_documents_complete, parse_notification

        import_saldeo_company_names(self._xlsx([["x", "DEMOŻ.", "demo-" + NIP]]), 1)
        label = "Aktualna pełna nazwa w Saldeo (DEMOZ\u0307.)"
        with get_conn() as conn:
            account = conn.execute("INSERT INTO konta_email (email) VALUES ('mail@example.test') RETURNING id").fetchone()[0]
            folder = conn.execute("INSERT INTO foldery_email (konto_id, server_name) VALUES (%s, 'INBOX') RETURNING id",
                                  (account,)).fetchone()[0]
            for uid, name in enumerate((label, "Aktualna pełna nazwa w Saldeo (DEMOŻ)"), 1):
                conn.execute("INSERT INTO wiadomosci_email(konto_id, folder_id, uid, temat) VALUES (%s, %s, %s, %s)",
                             (account, folder, str(uid), f"{name} Rozliczenie ZUS za miesiąc grudzień 2026"))
        result = saldeo_status.rescan_saldeo_emails({"2026-12"})
        self.assertEqual((result["matched"], result["unknown_company"], result["changed"]), (1, 1, 0))
        notification = parse_notification(f"Klient ({label}) informuje o dostarczeniu kompletu dokumentów za 11/2026")
        self.assertEqual(notification, (label, "2026-11"))
        self.assertEqual(mark_documents_complete(*notification), "ok")
        self.assertEqual(mark_documents_complete("Aktualna pełna nazwa w Saldeo (DEMOŻ)", "2026-10"), "brak_firmy")

    def test_sent_results_automatically_tick_complete_documents(self):
        from app.db.dao_monthly import get_month_status, save_month_status
        save_month_status(self.firma, "2026-11", {"etap": "Wysłane wyniki"})
        manual = get_month_status(self.firma, "2026-11")
        self.assertEqual(manual["dokumenty_dostarczone"], 1)
        save_month_status(self.firma, "2026-12", {"etap": "Zaksięgowane"})
        self.assertEqual(get_month_status(self.firma, "2026-12")["dokumenty_dostarczone"], 0)


if __name__ == "__main__":
    unittest.main()
