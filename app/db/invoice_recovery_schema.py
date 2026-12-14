"""Preserve billing ownership in the trash and payment evidence from KSeF."""

from app.invoices.positions import decode_positions

VERSION = '20261214_01'


def apply(conn):
    conn.execute('ALTER TABLE faktury ADD COLUMN IF NOT EXISTS ksef_paid_in_full boolean')
    conn.execute('''
        ALTER TABLE faktury_uslugi_dodatkowe
            ADD COLUMN IF NOT EXISTS trash_id integer REFERENCES faktury_kosz(id) ON DELETE RESTRICT,
            ALTER COLUMN invoice_id DROP NOT NULL
    ''')
    conn.execute('''
        ALTER TABLE faktury_uslugi_dodatkowe DROP CONSTRAINT IF EXISTS faktury_uslugi_dodatkowe_owner_check,
            ADD CONSTRAINT faktury_uslugi_dodatkowe_owner_check
                CHECK ((invoice_id IS NULL) <> (trash_id IS NULL))
    ''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_faktury_uslugi_dodatkowe_trash ON faktury_uslugi_dodatkowe(trash_id)')
    for trash_id, company_id, month, raw_positions in conn.execute("""
        SELECT id, firma_id, miesiac, faktura_json->>'pozycje_json' FROM faktury_kosz
        WHERE restored_at IS NULL AND faktura_json->>'rodzaj' = 'faktura'
          AND faktura_json->>'eksportowana' = '1'
        ORDER BY id
    """).fetchall():
        service_ids = {row_id for item in decode_positions(raw_positions) if isinstance(item, dict)
                       and type(row_id := item.get('extra_service_row_id')) is int}
        if service_ids:
            conn.execute("""
                INSERT INTO faktury_uslugi_dodatkowe(extra_service_row_id, trash_id)
                SELECT id, %s FROM uslugi_dodatkowe_firma
                WHERE id = ANY(%s) AND firma_id = %s AND miesiac = %s
                ON CONFLICT (extra_service_row_id) DO UPDATE SET invoice_id = NULL, trash_id = EXCLUDED.trash_id
                WHERE EXISTS (
                    SELECT 1 FROM faktury i WHERE i.id = faktury_uslugi_dodatkowe.invoice_id AND i.eksportowana = 0
                )
            """, (trash_id, sorted(service_ids), company_id, month))
    conn.execute("""
        INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
        ON CONFLICT(klucz) DO UPDATE SET wartosc = excluded.wartosc
    """, (VERSION,))
