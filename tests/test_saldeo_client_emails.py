from email.message import EmailMessage
import unittest
from unittest.mock import MagicMock, patch

from app.utils import saldeo_client_emails as saldeo


class SaldeoClientEmailTests(unittest.TestCase):
    def test_preview_uses_to_and_requires_unique_company_match(self):
        subject = "Klient Rozliczenie ZUS za miesiąc wrzesień 2026"
        company = {"id": 1, "nazwa": "Klient", "nazwa_saldeo_firmy": "Klient", "adres_email": ""}
        row = {"id": 10, "konto_id": 2, "server_name": "INBOX", "uid": "5",
               "temat": subject, "nadawca": saldeo.SALDEO_SENDER}
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = saldeo.SALDEO_SENDER
        message["To"] = "Klient <kontakt@example.com>, biuro@example.org, drugi@example.com"
        message["Cc"] = "ksiegowa@example.org"
        message["Bcc"] = "ukryty@example.org"

        conn = MagicMock()

        def run(companies):
            conn.execute.side_effect = [MagicMock(fetchall=lambda: companies),
                                        MagicMock(fetchall=lambda: [{"email": "biuro@example.org"}]),
                                        MagicMock(fetchall=lambda: [row])]
            return saldeo.preview_client_emails(7)["rows"]

        with patch.object(saldeo, "is_administrator", return_value=True), \
             patch.object(saldeo, "get_conn") as connect, \
             patch.object(saldeo, "fetch_message_from_imap", return_value=message) as fetch:
            connect.return_value.__enter__.return_value = conn
            self.assertEqual(run([company])[0]["addresses"], ["drugi@example.com", "kontakt@example.com"])
            self.assertEqual(run([company, {**company, "id": 2}]), [])
            self.assertEqual(run([{**company, "adres_email": "istniejacy@example.com"}]), [])
        fetch.assert_called_once_with(2, "INBOX", "5", expected_row_id=10)

    def test_contact_preview_matches_full_and_short_labels_to_the_same_company(self):
        company = {"id": 1, "nazwa": "Firma Testowa", "nazwa_saldeo_firmy": "TEST.", "adres_email": ""}
        subject_tail = " Rozliczenie ZUS za miesiąc listopad 2026"
        row = {"temat": "TEST." + subject_tail, "nadawca": saldeo.SALDEO_SENDER}
        message = EmailMessage()
        message["Subject"] = "Aktualna nazwa w Saldeo (TEST.)" + subject_tail
        message["From"] = saldeo.SALDEO_SENDER
        message["To"] = "kontakt@example.com"

        result = saldeo.collect_client_emails([company], set(), [row], lambda _row: message)
        self.assertEqual(result["rows"][0]["company_id"], 1)
        self.assertEqual(result["rows"][0]["addresses"], ["kontakt@example.com"])
        message.replace_header("Subject", "Aktualna nazwa w Saldeo (TEST)" + subject_tail)
        self.assertEqual(saldeo.collect_client_emails([company], set(), [row], lambda _row: message)["rows"], [])

    def test_apply_only_updates_the_empty_contact_field(self):
        with patch.object(saldeo, "is_administrator", return_value=True), \
             patch.object(saldeo, "get_conn") as connect:
            conn = connect.return_value.__enter__.return_value
            conn.execute.return_value.rowcount = 0
            updated = saldeo.apply_client_emails([
                {"company_id": 1, "saldeo_name": "Klient", "address": "kontakt@example.com"},
            ], 7)
        self.assertEqual(updated, 0)
        sql, params = conn.execute.call_args.args
        self.assertIn("COALESCE(TRIM(adres_email), '') = ''", sql)
        self.assertNotIn("email_faktury", sql)
        self.assertEqual(params, ("kontakt@example.com", 1, "Klient"))


class SaldeoDesktopImportTests(unittest.TestCase):
    def test_preview_reads_synced_mail_without_an_import_operation(self):
        from app.remote import saldeo_client_emails as desktop

        subject = "Klient Rozliczenie ZUS za miesiąc wrzesień 2026"
        company = {"id": 1, "nazwa": "Klient", "nazwa_saldeo_firmy": "Klient", "adres_email": ""}
        row = {"id": 10, "konto_id": 2, "server_name": "INBOX", "uid": "5", "message_id": "<5@example.com>",
               "temat": subject, "nadawca": saldeo.SALDEO_SENDER}
        message = EmailMessage()
        message["Message-ID"] = row["message_id"]
        message["Subject"] = subject
        message["From"] = saldeo.SALDEO_SENDER
        message["To"] = "kontakt@example.com"
        message["Cc"] = "biuro@example.org"

        with patch.object(desktop, "is_administrator", return_value=True), \
             patch.object(desktop, "get_all_email_accounts", return_value=[{"id": 2, "email": "biuro@example.org"}]), \
             patch.object(desktop, "list_companies", return_value=[{"id": 1}]), \
             patch.object(desktop, "get_company", return_value=company), \
             patch.object(desktop, "search_messages", return_value=[row]), \
             patch.object(desktop, "read_message", return_value=message.as_bytes()), \
             patch.object(desktop, "load_raw_message") as raw, \
             patch.object(saldeo, "preview_client_emails") as remote:
            result = desktop.preview_client_emails(7)
        self.assertEqual(result["rows"][0]["addresses"], ["kontakt@example.com"])
        self.assertEqual(result["unreadable"], 0)
        raw.assert_not_called()
        remote.assert_not_called()

    def test_mismatched_local_message_uses_already_stored_copy(self):
        from app.remote import saldeo_client_emails as desktop

        row = {"id": 10, "konto_id": 2, "server_name": "INBOX", "uid": "5", "message_id": "<5@example.com>"}
        with patch.object(desktop, "read_message", return_value=b"Message-ID: <old@example.com>\r\n\r\n"), \
             patch.object(desktop, "load_raw_message", return_value=b"To: kontakt@example.com\r\n\r\n") as raw:
            self.assertEqual(str(desktop._read_stored_headers(row)["To"]), "kontakt@example.com")
        raw.assert_called_once_with(10)

    def test_older_server_uses_normal_company_editor_and_preserves_a_filled_address(self):
        from types import SimpleNamespace
        from app.remote import saldeo_client_emails as desktop

        rows = [{"company_id": key, "saldeo_name": "Klient", "address": "kontakt@example.com"} for key in (1, 2)]
        companies = [{"nazwa_saldeo_firmy": "Klient", "adres_email": address}
                     for address in ("", "existing@example.com")]
        with patch.object(desktop, "client", return_value=SimpleNamespace(server_features=set())), \
             patch.object(desktop, "is_administrator", return_value=True), \
             patch.object(desktop, "get_company", side_effect=companies), \
             patch.object(desktop, "save_company") as save:
            self.assertEqual(desktop.apply_client_emails(rows, 7), 1)
        save.assert_called_once_with({"id": 1, "adres_email": "kontakt@example.com"}, 7)
