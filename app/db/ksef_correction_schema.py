"""Keep the original invoice reference for corrections downloaded from KSeF."""

VERSION = '20261213_02'


def apply(conn):
    conn.execute('ALTER TABLE faktury ADD COLUMN IF NOT EXISTS ksef_correction_origin jsonb')
    conn.execute('''
        CREATE INDEX IF NOT EXISTS idx_faktury_kosz_active_ksef ON faktury_kosz(ksef_numer)
        WHERE restored_at IS NULL AND ksef_numer IS NOT NULL
    ''')
    conn.execute('''
        INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
        ON CONFLICT(klucz) DO UPDATE SET wartosc = excluded.wartosc
    ''', (VERSION,))
