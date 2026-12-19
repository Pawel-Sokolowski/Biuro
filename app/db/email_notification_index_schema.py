"""Index the latest stored message ID per mail account."""

VERSION = '20261218_01'


def apply(conn):
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_email_account_message_id
                    ON wiadomosci_email (konto_id, id)""")
    conn.execute("""INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
                    ON CONFLICT(klucz) DO UPDATE SET wartosc = excluded.wartosc""", (VERSION,))
