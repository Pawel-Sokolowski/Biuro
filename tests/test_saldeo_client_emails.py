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


class SaldeoImportCompatibilityTests(unittest.TestCase):
    def test_older_server_denial_explains_service_update(self):
        from types import SimpleNamespace
        from app.remote import saldeo_client_emails as desktop

        with patch.object(desktop, "client", return_value=SimpleNamespace(server_features=set())), \
             patch.object(saldeo, "preview_client_emails", side_effect=desktop.OfficePermissionDenied("Brak uprawnień")):
            with self.assertRaisesRegex(desktop.OfficePermissionDenied, "usługa HTTPS Biuro"):
                desktop.preview_client_emails(7)

    def test_server_with_feature_preserves_permission_denial(self):
        from types import SimpleNamespace
        from app.remote import saldeo_client_emails as desktop

        connection = SimpleNamespace(server_features={"saldeo_client_emails"})
        with patch.object(desktop, "client", return_value=connection), \
             patch.object(saldeo, "apply_client_emails", side_effect=desktop.OfficePermissionDenied("Brak uprawnień")):
            with self.assertRaisesRegex(desktop.OfficePermissionDenied, "^Brak uprawnień$"):
                desktop.apply_client_emails([], 7)

    def test_original_import_server_can_succeed_without_feature_advertisement(self):
        from types import SimpleNamespace
        from app.remote import saldeo_client_emails as desktop

        result = {"rows": [], "unreadable": 0}
        with patch.object(desktop, "client", return_value=SimpleNamespace(server_features=set())), \
             patch.object(saldeo, "preview_client_emails", return_value=result):
            self.assertEqual(desktop.preview_client_emails(7), result)
