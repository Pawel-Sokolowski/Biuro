"""Delivery audit for issued invoices."""

VERSION = '20261204_02'


def apply(conn):
    execute = getattr(conn, 'exec_driver_sql', conn.execute)
    execute("""
        CREATE TABLE IF NOT EXISTS invoice_email_history (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            invoice_id INTEGER NOT NULL REFERENCES faktury(id) ON DELETE CASCADE,
            account_id INTEGER NOT NULL,
            sender TEXT NOT NULL,
            recipients TEXT NOT NULL,
            message_id TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL,
            started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            accepted_at TIMESTAMPTZ,
            finished_at TIMESTAMPTZ,
            detail TEXT
        )
    """)
    execute("""
        CREATE INDEX IF NOT EXISTS idx_invoice_email_history_invoice
        ON invoice_email_history (invoice_id, id DESC)
    """)
    execute("""
        CREATE INDEX IF NOT EXISTS idx_invoice_email_history_recovery
        ON invoice_email_history (accepted_at)
        WHERE status = 'sending' AND accepted_at IS NOT NULL
    """)

    execute("""
        INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
        ON CONFLICT (klucz) DO UPDATE SET wartosc = EXCLUDED.wartosc
    """, (VERSION,))
