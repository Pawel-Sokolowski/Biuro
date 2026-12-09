"""Remember office accounts seen in statement headers."""

VERSION = '20261209_02'


def apply(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bank_statement_accounts (
            account text PRIMARY KEY
        )
    """)
    conn.execute("""
        INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
        ON CONFLICT(klucz) DO UPDATE SET wartosc = EXCLUDED.wartosc
    """, (VERSION,))
