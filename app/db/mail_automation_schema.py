"""Indexes for the inbox records used by the backup and Saldeo automations."""

VERSION = '20261210_01'
ACTIVE_MAIL = 'COALESCE(usunieta, 0) = 0'
BACKUP_SUBJECT = "(temat ILIKE '%backup%' OR temat ILIKE '%kopi%')"
SALDEO_SUBJECT = "temat ILIKE '%Rozliczenie%'"


def apply(conn):
    conn.execute(f"""
        CREATE INDEX IF NOT EXISTS idx_email_backup_latest ON wiadomosci_email(konto_id, data DESC NULLS LAST, id DESC)
        WHERE {ACTIVE_MAIL}
    """)
    conn.execute(f"""
        CREATE INDEX IF NOT EXISTS idx_email_backup_reports ON wiadomosci_email(konto_id, data DESC NULLS LAST, id DESC)
        WHERE {ACTIVE_MAIL} AND {BACKUP_SUBJECT}
    """)
    conn.execute(f"""
        CREATE INDEX IF NOT EXISTS idx_email_saldeo_results ON wiadomosci_email(saldeo_przetworzona, id)
        WHERE {ACTIVE_MAIL} AND {SALDEO_SUBJECT}
    """)
    conn.execute("""
        INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
        ON CONFLICT(klucz) DO UPDATE SET wartosc = excluded.wartosc
    """, (VERSION,))
