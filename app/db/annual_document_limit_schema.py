"""Keep one annual document limit activity per company and calendar year."""

VERSION = '20261211_02'


def apply(conn):
    conn.execute("""
        ALTER TABLE uslugi_dodatkowe_firma
            ADD COLUMN IF NOT EXISTS rozliczenie_limitu_rok INTEGER
    """)
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_uslugi_rozliczenie_limitu
        ON uslugi_dodatkowe_firma(firma_id, rozliczenie_limitu_rok)
        WHERE rozliczenie_limitu_rok IS NOT NULL
    """)
    conn.execute("""
        INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
        ON CONFLICT(klucz) DO UPDATE SET wartosc = excluded.wartosc
    """, (VERSION,))
