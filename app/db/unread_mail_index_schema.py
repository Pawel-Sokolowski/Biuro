"""Index counts of unread mail across the office and in individual folders."""

VERSION = '20261202_01'


def apply(conn):
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_email_unread_account_folder
                    ON wiadomosci_email(konto_id, folder_id)
                    WHERE COALESCE(przeczytana, 0) = 0 AND COALESCE(usunieta, 0) = 0""")
    conn.execute("""INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
                    ON CONFLICT(klucz) DO UPDATE SET wartosc=EXCLUDED.wartosc""", (VERSION,))
