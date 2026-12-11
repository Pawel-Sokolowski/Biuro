"""First observation dates for the two Saldeo settlement statuses."""

VERSION = '20261211_01'


def apply(conn):
    conn.execute("""
        ALTER TABLE statusy_miesieczne
            ADD COLUMN IF NOT EXISTS saldeo_ksiegowosc_wykryto DATE,
            ADD COLUMN IF NOT EXISTS saldeo_kadry_wykryto DATE
    """)
    conn.execute("""
        INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
        ON CONFLICT(klucz) DO UPDATE SET wartosc = excluded.wartosc
    """, (VERSION,))
