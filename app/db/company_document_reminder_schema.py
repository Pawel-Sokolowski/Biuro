"""Company-level choice for delivery of document reminders."""

VERSION = '20261215_01'


def apply(conn):
    conn.execute('''
        ALTER TABLE firmy ADD COLUMN IF NOT EXISTS bez_przypomnien_o_dokumentach integer NOT NULL DEFAULT 0
    ''')
    conn.execute("""
        INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
        ON CONFLICT(klucz) DO UPDATE SET wartosc = excluded.wartosc
    """, (VERSION,))
