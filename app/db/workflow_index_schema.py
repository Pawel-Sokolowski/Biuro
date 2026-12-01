"""Indexes for the dashboard, company notes and monthly invoice generation."""

VERSION = '20261201_01'


def apply(conn):
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_dokumenty_data_firma
                    ON dokumenty(data_wyst, firma_id)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_uslugi_firma_miesiac_fakturowane
                    ON uslugi_dodatkowe_firma(firma_id, miesiac) WHERE fakturowac = 1""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_company_notes_firma_data_id
                    ON company_notes(firma_id, data_utworzenia DESC, id DESC)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_zadania_pracownik_status_termin
                    ON zadania(pracownik_id, status, termin)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_czasomierze_pracownik_start
                    ON czasomierze(pracownik_id, rozpoczecie)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_czasomierze_pracownik_miesiac
                    ON czasomierze(pracownik_id, miesiac)""")
    conn.execute("""INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
                    ON CONFLICT(klucz) DO UPDATE SET wartosc=EXCLUDED.wartosc""", (VERSION,))
