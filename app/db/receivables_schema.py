"""Store the payment date agreed with the buyer separately from the due date."""

VERSION = '20261216_01'


def apply(conn):
    conn.execute('ALTER TABLE faktury ADD COLUMN IF NOT EXISTS promised_payment_date date')
    conn.execute("""
        INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
        ON CONFLICT(klucz) DO UPDATE SET wartosc = excluded.wartosc
    """, (VERSION,))
