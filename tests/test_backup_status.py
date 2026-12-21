import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from app.db.dao_app_settings import set_setting
from app.utils import backup_status
from app.utils.backup_status import backup_name, find_log_file, match_company, get_backup_status, parse_backup_log
from tests.base import DbTestCase

SAMPLE = """Connection timed out.
    2026-10-15 01:15 The file "E:\\backup_baz\\_S_C__20261014.BAK" has been compressed
    2026-10-15 01:15 Compressing the file "E:\\backup_baz\\Kowalski_Jan_20261014.BAK" into "\\\\nas6t\\backup\\x.zip"
    2026-10-15 01:15 The file "E:\\backup_baz\\Jan_20261014.BAK" has been compressed
    2026-10-15 01:15 Compressing the file "E:\\backup_baz\\Monika_20261014.BAK" into "\\\\nas6t\\backup\\x.zip"
"""


class ParseTests(unittest.TestCase):
    def test_connection_error_keeps_a_quoted_database_name_with_spaces_and_periods(self):
        copied = '2026-10-15 01:10 The file "Firma Testowa.KH_20261014.BAK" has been compressed\n'
        failed = '2026-10-15 01:11 Cannot connect to "Firma Testowa.KH"\n'
        parsed = parse_backup_log(copied + failed)
        self.assertEqual(list(parsed['databases']), ['Firma Testowa.KH'])
        self.assertEqual(parsed['databases']['Firma Testowa.KH']['error'], failed.split(' ', 2)[2].strip())

    def test_backup_done_line_is_not_an_error(self):
        text = (
            '2026-10-22 01:12 Compressing the file "E:\\b\\Alfa_20261021.BAK" into "\\\\nas\\Alfa.zip"\n'
            '2026-10-22 01:20 The file "E:\\b\\Alfa_20261021.BAK" has been compressed\n'
            '2026-10-22 01:21 Backup done for the task "ENOVA". Errors: 0\n'
        )
        self.assertIsNone(parse_backup_log(text)["error"])
        failed = text + '2026-10-22 01:22 Error: connection timed out while checking for update\n'
        self.assertIsNone(parse_backup_log(failed)["error"])
        versions = text + '2026-10-22 01:23 Error checking for new versions: connection failed\n'
        self.assertIsNone(parse_backup_log(versions)["error"])
        generic = text + '2026-10-22 01:24 Error: something went wrong\n'
        self.assertIsNone(parse_backup_log(generic)["error"])
        broken = text + '2026-10-22 01:22 Cannot connect to Baza1\n'
        parsed = parse_backup_log(broken)
        self.assertIn("Baza1", parsed["error"])
        self.assertIn("Cannot connect", parsed["databases"]["Baza1"]["error"])

    def test_sample_log(self):
        parsed = parse_backup_log(SAMPLE)
        self.assertEqual(parsed["last_success"], datetime(2026, 10, 15, 1, 15))
        self.assertEqual(parsed["files"], 2)
        self.assertIsNone(parsed["error"])

    def test_timed_out_is_ignored_and_database_error_is_reported(self):
        self.assertIsNone(parse_backup_log(SAMPLE + "Connection timed out.\n")["error"])
        parsed = parse_backup_log(SAMPLE + "2026-10-15 01:30 Cannot connect to Monika\n")
        self.assertIn("Monika", parsed["error"])
        self.assertEqual(parsed["databases"]["Monika"]["error"], "Cannot connect to Monika")

    def test_per_database_results(self):
        dbs = parse_backup_log(SAMPLE)["databases"]
        self.assertEqual(list(dbs), ["Jan", "Kowalski_Jan", "Monika", "S_C"])
        self.assertIsNone(dbs["Kowalski_Jan"]["last_success"])
        self.assertIsNotNone(dbs["Jan"]["last_success"])
        self.assertIsNone(dbs["Monika"]["last_success"])

    def test_backup_name_and_company_match(self):
        self.assertEqual(backup_name(r"E:\backup_baz\Kowalski_Jan_20261014.BAK"), "Kowalski_Jan")
        firmy = [{"nazwa": "KOWALSKI JAN Usługi", "nazwa_skrocona": None}]
        self.assertEqual(match_company("Kowalski_Jan", firmy), "KOWALSKI JAN Usługi")
        self.assertIsNone(match_company("Monika", firmy))

    def test_status_matches_exact_aliases_before_fuzzy_and_keeps_ambiguity(self):
        companies = [
            {"id": 1, "nazwa": "Jan Nowak Usługi", "nazwa_skrocona": "Jan Nowak", "nazwa_saldeo": "Jan-Nowak"},
            {"id": 2, "nazwa": "Jan Nowak Handel", "nazwa_saldeo": "Duplikat"},
            {"id": 3, "nazwa": "Marek Mazur", "nazwa_skrocona": "Duplikat"},
            {"id": 4, "nazwa": "Wioleta Sztolc"},
        ]
        log = "\n".join(
            f'2026-10-15 01:15 The file "{name}_20261014.BAK" has been compressed'
            for name in ("Jan_Nowak", "Duplikat", "Mazur", "Wioleta_Sztol")
        )
        with patch.object(backup_status, "_company_rows", return_value=companies), \
             patch.object(backup_status, "get_setting", return_value=None):
            status = backup_status._status_from_log(parse_backup_log(log), datetime(2026, 10, 15, 9))
        self.assertEqual({row["nazwa"]: row["firma_id"] for row in status["bazy"]}, {
            "Jan_Nowak": 1, "Duplikat": None, "Mazur": 3, "Wioleta_Sztol": 4,
        })

    def test_empty_log(self):
        self.assertIsNone(parse_backup_log("")["last_success"])

    def test_new_failed_attempt_keeps_the_date_of_the_last_successful_copy(self):
        text = ('2026-10-14 08:00 The file "C:\\b\\Alfa_20261013.BAK" has been compressed\n'
                '2026-10-15 08:00 Compressing the file "C:\\b\\Alfa_20261014.BAK"\n'
                '2026-10-15 08:01 Could not connect to Alfa\n')
        result = parse_backup_log(text)["databases"]["Alfa"]
        self.assertEqual(str(result["file_date"]), "2026-10-13")
        self.assertTrue(result["error"])

    def test_success_for_another_database_does_not_clear_a_failure(self):
        failed = '2026-10-15 01:10 Cannot connect to Alfa\n'
        other = '2026-10-15 01:11 The file "Beta_20261014.BAK" has been compressed\n'
        fixed = '2026-10-15 01:12 The file "Alfa_20261014.BAK" has been compressed\n'
        self.assertIn('Alfa', parse_backup_log(failed + other)['error'])
        self.assertIsNone(parse_backup_log(failed + other + fixed)['error'])

    def test_older_log_section_does_not_restore_errors_after_a_successful_copy(self):
        success = (
            '2026-10-15 01:12 The file "Alfa_20261014.BAK" has been compressed\n'
            '2026-10-15 01:13 Backup done for the task "ENOVA". Errors: 0\n'
        )
        failure = (
            '2026-10-14 01:11 Cannot connect to Alfa\n'
            '2026-10-14 01:12 Backup done for the task "ENOVA". Errors: 1\n'
        )
        parsed = parse_backup_log(success + failure)
        self.assertIsNone(parsed["error"])
        self.assertIsNone(parsed["databases"]["Alfa"]["error"])
        self.assertEqual(parsed["last_seen"], datetime(2026, 10, 15, 1, 13))
        self.assertEqual(parsed["files"], 1)


class StatusTests(DbTestCase):
    def setUp(self):
        super().setUp()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.log = Path(self.dir.name) / "backup.log"
        self.log.write_text(SAMPLE, encoding="utf-8")

    def test_not_configured(self):
        self.assertEqual(get_backup_status()["stan"], "brak_konfiguracji")

    def test_fresh_stale_and_folder(self):
        set_setting("backup_log_path", str(self.log))
        self.assertEqual(get_backup_status(datetime(2026, 10, 15, 9, 0))["stan"], "ok")
        self.assertEqual(get_backup_status(datetime(2026, 10, 20, 9, 0))["stan"], "nieaktualna")
        set_setting("backup_log_path", self.dir.name)
        self.assertEqual(find_log_file(self.dir.name), self.log)
        self.assertEqual(get_backup_status(datetime(2026, 10, 15, 9, 0))["stan"], "ok")

    def test_status_lists_databases(self):
        set_setting("backup_log_path", str(self.log))
        status = get_backup_status(datetime(2026, 10, 15, 9, 0))
        states = {b["nazwa"]: b["stan"] for b in status["bazy"]}
        self.assertEqual(states["Jan"], "ok")
        self.assertEqual(states["Monika"], "blad")

    def test_dashboard_flags_a_partial_backup_run(self):
        self.log.write_text('2026-10-15 01:10 Cannot connect to Alfa\n'
                            '2026-10-15 01:11 The file "Beta_20261014.BAK" has been compressed\n'
                            '2026-10-15 01:12 Done for the task "Enova". Errors: 1.\n', encoding='utf-8')
        set_setting('backup_log_path', str(self.log))
        status = get_backup_status(datetime(2026, 10, 15, 9, 0))
        self.assertEqual(status['stan'], 'blad')
        self.assertEqual({row['nazwa']: row['stan'] for row in status['bazy']}, {'Alfa': 'blad', 'Beta': 'ok'})

    def test_recent_copy_of_old_dump_is_stale(self):
        self.log.write_text('2026-12-11 00:31 The file "Alfa_20261126.BAK" has been added to the monolithic archive.\n'
                            '2026-12-11 00:32 The file "Beta_20261210.BAK" has been added to the monolithic archive.\n',
                            encoding='utf-8')
        set_setting('backup_log_path', str(self.log))
        status = get_backup_status(datetime(2026, 12, 11, 9))
        self.assertEqual(status['stan'], 'nieaktualna')
        self.assertIn('Nieaktualne zrzuty baz: 1', status['komunikat'])
        self.assertEqual({row['nazwa']: row['stan'] for row in status['bazy']}, {'Alfa': 'nieaktualna', 'Beta': 'ok'})

    def test_missing_path(self):
        set_setting("backup_log_path", str(Path(self.dir.name) / "nie_ma.log"))
        self.assertEqual(get_backup_status()["stan"], "brak_logu")

    def test_newer_email_log_takes_precedence_over_the_available_file(self):
        set_setting("backup_log_path", str(self.log))
        set_setting("backup_mail_log_text", SAMPLE.replace("2026-10-15 01:", "2026-10-16 01:"))
        status = get_backup_status(datetime(2026, 10, 16, 10, 0))
        self.assertEqual(status["ostatnia_kopia"].day, 16)

    def test_recent_file_activity_cannot_hide_a_newer_backup_from_mail(self):
        self.log.write_text(SAMPLE + '\n2026-10-17 12:44:00 Checking for updates...\n', encoding='utf-8')
        set_setting('backup_log_path', str(self.log))
        set_setting('backup_mail_log_text', SAMPLE.replace('2026-10-15 01:', '2026-10-16 01:'))
        status = get_backup_status(datetime(2026, 10, 17, 15, 0))
        self.assertEqual(status['ostatnia_kopia'].day, 16)


if __name__ == "__main__":
    unittest.main()
