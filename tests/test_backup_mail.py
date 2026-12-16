import unittest
from email.message import EmailMessage
from unittest import mock

from app.db.dao_app_settings import get_setting, set_setting
from app.db.dao_conn import get_conn
from app.utils import backup_mail
from app.utils.backup_status import get_backup_status, parse_backup_log
from tests.base import DbTestCase

LOG = """  2026-10-15 01:15 The file "E:\\backup_baz\\Alfa_S_C__20261014.BAK" has been compressed
    2026-10-15 01:15 Compressing the file "E:\\backup_baz\\Kowalski_Jan_20261014.BAK" into "\\\\nas6t\\backup\\bazy_enova\\backup_baz 2026-10-15 01;14;37 (Full).zip"
    2026-10-15 01:15 The file "E:\\backup_baz\\Kowalski_Jan_20261014.BAK" has been compressed
    2026-10-15 01:15 Compressing the file "E:\\backup_baz\\Nowak_Anna_20261014.BAK" into "\\\\nas6t\\backup\\x.zip"
    2026-10-15 01:16 The file "E:\\backup_baz\\Nowak_Anna_20261014.BAK" has been compressed
    2026-10-15 01:16 Compressing the file "E:\\backup_baz\\Wisniewska_Ewa_20261014.BAK" into "\\\\nas6t\\backup\\x.zip"
"""
COBIAN_LOG = r'''This is an automatic mail message from Cobian Reflector.
Cobian Reflector 2026-12-10.txt
    2026-12-10 22:30:01 Backing up the task "enova"
Cobian Reflector 2026-12-11.txt
    2026-12-11 00:30:01 The directory "E:\backup_baz" is being added to the monolithic archive...
    2026-12-11 00:30:24 The file "E:\backup_baz\Alfa_S_C__20261210.BAK" has been added to the monolithic archive.
    2026-12-11 00:30:48 The file "E:\backup_baz\Kowalski_Jan_20261210.BAK" has been added to the monolithic archive.
'''


def plain_message(body):
    msg = EmailMessage()
    msg["From"] = "Backup <powiadomienia@demo.example>"
    msg.set_content(body)
    return msg


class MailBodyTests(unittest.TestCase):
    def test_plain_body(self):
        self.assertIn("Kowalski_Jan", backup_mail.message_log_text(plain_message(LOG)))

    def test_reads_files_added_to_cobian_archive_after_midnight(self):
        parsed = parse_backup_log(backup_mail.message_log_text(plain_message(COBIAN_LOG)))
        self.assertEqual(parsed['files'], 2)
        self.assertEqual(str(parsed['last_success']), '2026-12-11 00:30:48')
        self.assertEqual(str(parsed['databases']['Alfa_S_C']['file_date']), '2026-12-10')

    def test_reads_both_daily_cobian_attachments_when_a_backup_spans_midnight(self):
        msg = plain_message('Raport w załącznikach.')
        for day, line in (
            ('2026-12-11', r'2026-12-11 00:01:00 The file "E:\backup\Beta_20261210.BAK" has been added to the monolithic archive.'),
            ('2026-12-10', r'2026-12-10 23:59:00 The file "E:\backup\Alfa_20261210.BAK" has been added to the monolithic archive.'),
        ):
            msg.add_attachment(line.encode('utf-8'), maintype='text', subtype='plain', filename=f'Cobian Reflector {day}.txt')

        report = parse_backup_log(backup_mail.message_log_text(msg))
        self.assertEqual(set(report['databases']), {'Alfa', 'Beta'})
        self.assertEqual(str(report['last_success']), '2026-12-11 00:01:00')

    def test_prefers_new_backup_attachment_over_old_report_in_body(self):
        msg = plain_message(LOG)
        msg.add_attachment(COBIAN_LOG.encode('utf-8'), maintype='text', subtype='plain', filename='Cobian.log')
        parsed = parse_backup_log(backup_mail.message_log_text(msg))
        self.assertEqual(str(parsed['last_success']), '2026-12-11 00:30:48')

    def test_html_body_keeps_lines(self):
        msg = EmailMessage()
        msg.set_content("x")
        msg.clear_content()
        html = "<html><body>" + "<br>".join(line.strip() for line in LOG.splitlines()) + "</body></html>"
        msg.add_alternative(html, subtype="html")
        parsed = parse_backup_log(backup_mail.message_log_text(msg))
        self.assertEqual(sorted(parsed["databases"]), ["Alfa_S_C", "Kowalski_Jan", "Nowak_Anna", "Wisniewska_Ewa"])

    def test_html_table_rows_keep_date_and_message_apart(self):
        html = ("<table><tr><td>2026-10-22 01:12</td><td>Compressing the file "
                '"E:\\backup_baz\\Alfa_S_C__20261021.BAK" into "x.zip"</td></tr>'
                "<tr><td>2026-10-22 01:13</td><td>The file "
                '"E:\\backup_baz\\Alfa_S_C__20261021.BAK" has been compressed</td></tr></table>')
        parsed = parse_backup_log(backup_mail.html_to_text(html))
        self.assertIsNotNone(parsed["databases"]["Alfa_S_C"]["last_success"])

    def test_log_attachment_used_when_body_empty(self):
        msg = EmailMessage()
        msg["From"] = "powiadomienia@demo.example"
        msg.set_content(" ")
        msg.add_attachment(LOG.encode("utf-8"), maintype="text", subtype="plain", filename="backup.log")
        self.assertIn("Alfa_S_C", backup_mail.message_log_text(msg))

    def test_report_attachment_is_used_when_body_has_a_normal_message(self):
        msg = plain_message("Raport został załączony do wiadomości.")
        msg.add_attachment(b"Inne informacje", maintype="text", subtype="plain", filename="readme.txt")
        msg.add_attachment(LOG.encode("utf-16"), maintype="text", subtype="plain", filename="backup.log")
        self.assertIn("Alfa_S_C", backup_mail.message_log_text(msg))

    def test_user_sample_per_database(self):
        dbs = parse_backup_log(LOG)["databases"]
        self.assertEqual(str(dbs["Alfa_S_C"]["file_date"]), "2026-10-14")
        self.assertIsNotNone(dbs["Alfa_S_C"]["last_success"])
        self.assertIsNotNone(dbs["Nowak_Anna"]["last_success"])
        self.assertIsNone(dbs["Wisniewska_Ewa"]["last_success"])


class MailRefreshTests(DbTestCase):
    def setUp(self):
        super().setUp()
        conn = get_conn()
        conn.execute("INSERT INTO konta_email (email, systemowe) VALUES ('Powiadomienia@demo.example', 1)")
        conn.execute("INSERT INTO foldery_email (konto_id, server_name) VALUES (1, 'INBOX')")
        rows = [
            ("1", "Backup <noreply@enova.pl>", "Tue, 13 Oct 2026 09:00:00 +0200"),
            ("2", "powiadomienia@demo.example", "Tue, 13 Oct 2026 02:00:00 +0200"),
            ("3", "powiadomienia@demo.example", "Thu, 15 Oct 2026 02:00:00 +0200"),
        ]
        for uid, sender, date in rows:
            conn.execute(
                "INSERT INTO wiadomosci_email (konto_id, folder_id, uid, nadawca, data) VALUES (1, 1, %s, %s, %s)",
                (uid, sender, date),
            )
        conn.commit()
        conn.close()
        set_setting("password_reset_account_id", "1")

    def test_latest_mail_uses_stored_date_format_not_row_id(self):
        conn = get_conn()
        conn.execute("DELETE FROM wiadomosci_email WHERE konto_id = 1")
        # nagłówki są zapisywane od najnowszych, więc najnowszy mail ma najmniejsze id
        for uid, date in (("30", "2026-10-22 01:15"), ("20", "2026-10-21 01:15"), ("10", "2026-10-20 01:15")):
            conn.execute(
                "INSERT INTO wiadomosci_email (konto_id, folder_id, uid, nadawca, data) VALUES (1, 1, %s, 'x', %s)",
                (uid, date),
            )
        conn.commit()
        conn.close()
        self.assertEqual(backup_mail.find_latest_backup_mail()["uid"], "30")

    def test_latest_mail_from_sender(self):
        mail = backup_mail.find_latest_backup_mail()
        self.assertEqual(mail["uid"], "3")
        self.assertEqual(mail["server_name"], "INBOX")

    def test_refresh_stores_log_and_status_uses_it(self):
        with mock.patch("app.email.email_sync.fetch_message_from_imap", return_value=plain_message(LOG)) as fetch:
            result = backup_mail.refresh_backup_log_from_mail(sync_headers=False)
            again = backup_mail.refresh_backup_log_from_mail(sync_headers=False)
        self.assertTrue(result["ok"])
        self.assertEqual(fetch.call_count, 1)
        self.assertFalse(again["zmieniono"])
        self.assertEqual(get_setting("backup_mail_ref"), "1:mail:3")
        from datetime import datetime
        status = get_backup_status(datetime(2026, 10, 15, 9, 0))
        states = {b["nazwa"]: b["stan"] for b in status["bazy"]}
        self.assertEqual(states["Nowak_Anna"], "ok")
        self.assertEqual(states["Wisniewska_Ewa"], "blad")

    def test_worker_saves_dates_from_valid_report_and_skips_newer_mail_without_log(self):
        from app.utils.backup_status import stored_backup_dates
        from app.worker import mail_job

        company = self.make_company("ALFA S.C.")
        with get_conn() as conn:
            conn.execute("UPDATE konta_email SET serwer_imap='imap.example.test' WHERE id=1")
            conn.execute("UPDATE wiadomosci_email SET temat='Backup 11 (ENOVA)' WHERE uid='3'")
            conn.execute("INSERT INTO wiadomosci_email(konto_id, folder_id, uid, temat, data) "
                         "VALUES (1, 1, '4', 'Backup 11 (ENOVA)', '2026-10-16 02:00')")
        with (mock.patch("app.email.email_sync.sync_automatic_accounts", return_value=[]),
              mock.patch("app.email.email_sync.fetch_message_from_imap",
                         side_effect=[plain_message("Sprawdzam połączenie."), plain_message(LOG)]) as fetch):
            self.assertEqual(mail_job()["accounts"], 1)
        self.assertEqual([call.args[2] for call in fetch.call_args_list], ["4", "3"])
        self.assertEqual(stored_backup_dates()[company], ("2026-10-14", "2026-10-15 01:15"))
        self.assertEqual(get_setting("backup_mail_ref"), "1:mail:3")
        set_setting("backup_log_path", "/missing/backup.log")
        self.assertTrue(get_backup_status()["ostatnia_kopia"])

    def test_new_cobian_report_supersedes_cached_report_with_enova_in_subject(self):
        from app.utils.backup_status import stored_backup_dates

        company = self.make_company('ALFA S.C.')
        with get_conn() as conn:
            conn.execute("UPDATE wiadomosci_email SET temat='Backup ENOVA' WHERE uid='3'")
            conn.execute("INSERT INTO wiadomosci_email(konto_id, folder_id, uid, temat, data) "
                         "VALUES (1, 1, '4', 'Cobian Reflector', '2026-12-11 04:00')")
        set_setting('backup_mail_ref', '1:mail:3')
        set_setting('backup_mail_log_text', LOG)
        with mock.patch('app.email.email_sync.fetch_message_from_imap', return_value=plain_message(COBIAN_LOG)) as fetch:
            result = backup_mail.refresh_backup_log_from_mail(sync_headers=False)
        self.assertTrue(result['ok'])
        self.assertEqual(fetch.call_args.args[2], '4')
        self.assertEqual(stored_backup_dates()[company], ('2026-12-10', '2026-12-11 00:30'))

    def test_refresh_chooses_newest_copy_when_most_recent_mail_contains_an_old_log(self):
        from app.utils.backup_status import stored_backup_dates

        company = self.make_company('ALFA S.C.')
        with get_conn() as conn:
            conn.execute("INSERT INTO wiadomosci_email(konto_id, folder_id, uid, temat, data) VALUES "
                         "(1, 1, '4', 'Cobian Reflector', '2026-12-11 04:00'), "
                         "(1, 1, '5', 'Raport kopii', '2026-12-11 06:00')")
        with mock.patch('app.email.email_sync.fetch_message_from_imap',
                        side_effect=[plain_message(LOG), plain_message(COBIAN_LOG)]) as fetch:
            result = backup_mail.refresh_backup_log_from_mail(sync_headers=False, force=True)
        self.assertTrue(result['ok'])
        self.assertIn('2026-12-11 04:00', result['komunikat'])
        self.assertEqual([call.args[2] for call in fetch.call_args_list], ['5', '4'])
        self.assertEqual(stored_backup_dates()[company], ('2026-12-10', '2026-12-11 00:30'))

    def test_cached_log_displays_header_failure_without_overwriting_the_copy(self):
        set_setting('backup_mail_ref', '1:mail:3')
        set_setting('backup_mail_log_text', LOG)
        set_setting('backup_mail_date', '2026-10-15 02:00')
        with mock.patch.object(backup_mail, '_sync_inbox', return_value=False):
            result = backup_mail.refresh_backup_log_from_mail()
        self.assertTrue(result['ok'])
        self.assertFalse(result['zmieniono'])
        self.assertIn('2026-10-15 02:00', result['komunikat'])
        self.assertIn('Odświeżenie nagłówków IMAP nie powiodło się', result['komunikat'])

    def test_missing_account_reports_clearly(self):
        conn = get_conn()
        set_setting("password_reset_account_id", "")
        result = backup_mail.refresh_backup_log_from_mail(sync_headers=False)
        self.assertFalse(result["ok"])
        self.assertIn("konto systemowe", result["komunikat"].lower())

    def test_no_mail_reports_clearly(self):
        conn = get_conn()
        conn.execute("DELETE FROM wiadomosci_email WHERE konto_id = 1")
        conn.commit()
        conn.close()
        self.assertFalse(backup_mail.refresh_backup_log_from_mail(sync_headers=False)["ok"])


if __name__ == "__main__":
    unittest.main()
