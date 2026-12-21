from contextlib import nullcontext
from datetime import datetime
import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from app.db.dao_app_settings import get_setting
from app.db.dao_employees import add_email_account_for_employee
from app.email import email_sync
from app.email.email_storage import (
    account_has_headers, get_cached_messages, get_folder_id, save_folder, save_message_headers,
)
from tests.base import DbTestCase

_app = QApplication.instance() or QApplication(["biuro-tests"])


def header(uid):
    return {
        "uid": str(uid), "message_id": f"<{uid}@x>", "sender": "a@b.pl", "recipient": "c@d.pl",
        "subject": f"Temat {uid}", "date": "2026-01-01 10:00:00", "is_seen": False,
        "has_attachments": False,
    }


class ProgressTests(DbTestCase):
    def setUp(self):
        super().setUp()
        self.konto = add_email_account_for_employee(None, "biuro@x.pl", "imap", 993, "smtp", 465, "x")

    def fake_list(self, konto_id):
        for name, flags in (("INBOX", ""), ("INBOX.Sent", "\\Sent"), ("Dzienne", "\\Noselect"),
                            ("INBOX.Archiwum", "")):
            save_folder(konto_id, name, name, ".", flags)
        return True

    def test_first_sync_detection(self):
        self.assertTrue(email_sync.needs_initial_sync(self.konto))
        save_folder(self.konto, "INBOX", "INBOX", ".", "")
        self.assertTrue(email_sync.needs_initial_sync(self.konto))  # foldery bez nagłówków
        folder_id = get_folder_id(self.konto, "INBOX")
        save_message_headers(self.konto, folder_id, [header(1)])
        self.assertTrue(account_has_headers(self.konto))
        self.assertTrue(email_sync.needs_initial_sync(self.konto))  # same nagłówki nie kończą inicjalnego pobierania

    def test_interrupted_header_batch_is_retried_without_advancing_the_folder_snapshot(self):
        save_folder(self.konto, "INBOX", "INBOX")
        fail_fetch = True
        imap = mock.Mock()

        def uid(command, *args):
            if command == 'SEARCH':
                return 'OK', [b'1 2']
            value = args[0]
            if value == '1' and fail_fetch:
                raise TimeoutError('IMAP timeout')
            return 'OK', [(f'1 (UID {value} FLAGS ())'.encode(), b'Subject: Test\r\n\r\n')]

        imap.uid.side_effect = uid
        with mock.patch.object(email_sync, '_connect_imap', return_value=imap), \
                mock.patch.object(email_sync, '_select_folder', return_value=True), \
                mock.patch.object(email_sync, '_uidvalidity', return_value=None), \
                mock.patch.object(email_sync, '_shared_session', return_value=nullcontext(imap)), \
                mock.patch.object(email_sync, '_folder_status', return_value='MESSAGES=2,UIDNEXT=3'), \
                mock.patch.object(email_sync, 'account_sync_lock', side_effect=lambda *a, **kw: nullcontext(True)), \
                mock.patch.object(email_sync, 'sync_folder_flags', return_value=0), \
                mock.patch.object(email_sync, 'prefetch_recent'), \
                mock.patch.object(email_sync, 'HEADER_BATCH', 1), \
                mock.patch('app.email.sent_copies.retry_due_copies'):
            errors = email_sync.sync_automatic_accounts([{'id': self.konto}])
            self.assertIn('INBOX', errors[0])
            self.assertIsNone(get_setting(f'email_status_snapshot_{self.konto}'))
            fail_fetch = False
            self.assertEqual(email_sync.sync_automatic_accounts([{'id': self.konto}]), [])
        self.assertTrue(get_setting(f'email_status_snapshot_{self.konto}'))
        self.assertEqual({row['uid'] for row in get_cached_messages(self.konto, get_folder_id(self.konto, 'INBOX'))},
                         {'1', '2'})

    def test_prefetch_recent_uses_only_the_requested_newest_cached_uids(self):
        folder_id = save_folder(self.konto, 'INBOX', 'INBOX')
        save_message_headers(self.konto, folder_id, [header(uid) for uid in range(1, 5)])
        with mock.patch.object(email_sync, 'get_cached_messages', side_effect=AssertionError('unbounded header read')), \
                mock.patch.object(email_sync, 'prefetch_messages', return_value=2) as prefetch:
            self.assertEqual(email_sync.prefetch_recent(self.konto, 'INBOX', limit=2), 2)
        prefetch.assert_called_once_with(self.konto, 'INBOX', ['4', '3'])

    def test_all_folders_progress(self):
        calls = []
        recent = datetime.now().isoformat()

        def fetch(konto_id, folder, **kwargs):
            old = "2000-01-01" if folder == "INBOX" else None
            return [dict(header(1), date=recent), dict(header(2), date=old)]

        with mock.patch.object(email_sync, "list_folders_from_imap_and_store", self.fake_list), \
                mock.patch.object(email_sync, "fetch_headers", side_effect=fetch), \
                mock.patch.object(email_sync, "prefetch_messages", return_value=1) as prefetch:
            total = email_sync.sync_and_prefetch(
                self.konto, ["INBOX"], first_run=True, all_folders=True,
                on_progress=lambda *a: calls.append(a),
            )
        # INBOX + Sent + Archiwum (bez \Noselect)
        self.assertEqual(total, 6)
        self.assertEqual(calls[0], (0, 3, "INBOX", 0))
        self.assertEqual(calls[-1], (3, 3, "", 6))
        self.assertEqual(sorted(set(c[0] for c in calls)), [0, 1, 2, 3])
        self.assertFalse(email_sync.needs_initial_sync(self.konto))
        self.assertEqual([call.args[2] for call in prefetch.call_args_list], [["1"]] * 3)

    def test_incremental_only_listed_folders(self):
        self.fake_list(self.konto)
        synced = []
        with mock.patch.object(email_sync, "sync_folder", lambda k, f, **kwargs: synced.append(f) or 0):
            email_sync.sync_and_prefetch(self.konto, ["INBOX.Sent", "INBOX"])
        self.assertEqual(synced, ["INBOX.Sent", "INBOX"])

    def test_full_mailbox_only_when_requested(self):
        """Pełna synchronizacja pobiera wszystkie foldery bez ograniczenia daty."""
        history_windows = []

        def fetch(konto_id, folder, **kwargs):
            history_windows.append((folder, kwargs["history_days"]))
            return [dict(header(1), date="2000-01-01"), dict(header(2), date=None)]

        with mock.patch.object(email_sync, "list_folders_from_imap_and_store", self.fake_list), \
             mock.patch.object(email_sync, "fetch_headers", side_effect=fetch), \
             mock.patch.object(email_sync, "backfill_refs", return_value=0), \
             mock.patch.object(email_sync, "prefetch_messages", return_value=2) as prefetch:
            email_sync.sync_and_prefetch(self.konto, ["INBOX"], full_mailbox=True)

        self.assertEqual(
            {name for name, _ in history_windows},
            {"INBOX", "INBOX.Sent", "INBOX.Archiwum"},
        )
        self.assertTrue(all(days is None for _, days in history_windows))
        self.assertEqual([call.args[2] for call in prefetch.call_args_list], [["2", "1"]] * 3)

    def test_ordinary_sync_only_recent_messages_and_selected_folder(self):
        self.fake_list(self.konto)
        history_windows = []

        def fetch(konto_id, folder, **kwargs):
            history_windows.append(kwargs["history_days"])
            return [dict(header(uid), date=f"2026-01-{uid:02d}") for uid in range(1, 25)] + [dict(header(25), date=None)]

        with mock.patch.object(email_sync, "fetch_headers", side_effect=fetch), \
             mock.patch.object(email_sync, "backfill_refs", return_value=0), \
             mock.patch.object(email_sync, "get_cached_messages", side_effect=AssertionError("unbounded header read")), \
             mock.patch.object(email_sync, "prefetch_messages", return_value=0) as prefetch:
            email_sync.sync_and_prefetch(self.konto, ["INBOX"])

        self.assertEqual(history_windows, [email_sync.EMAIL_HISTORY_DAYS])
        prefetch.assert_called_once_with(self.konto, "INBOX", ["25", "24", "23", "22", "21"], strict=False)

    def test_prepopulated_headers_do_not_skip_initial_full_download(self):
        self.fake_list(self.konto)
        from app.email.email_storage import save_message_headers
        save_message_headers(self.konto, get_folder_id(self.konto, "INBOX"), [header(1)])
        self.assertTrue(email_sync.needs_initial_sync(self.konto))


if __name__ == "__main__":
    unittest.main()
