"""Persist which invoice document was approved for delivery."""

VERSION = '20261204_01'


def apply(conn):
    conn.execute("""ALTER TABLE faktury ADD COLUMN IF NOT EXISTS invoice_email_mode
                    TEXT NOT NULL DEFAULT 'ksef' CHECK (invoice_email_mode IN ('ksef', 'local'))""")
    conn.execute("""INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
                    ON CONFLICT(klucz) DO UPDATE SET wartosc=EXCLUDED.wartosc""", (VERSION,))
