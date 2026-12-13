"""Identify reminder attempts that definitely failed before delivery."""

VERSION = '20261213_01'


def apply(conn):
    conn.execute(
        'ALTER TABLE email_reminder_log ADD COLUMN IF NOT EXISTS retryable boolean NOT NULL DEFAULT false'
    )
    conn.execute("""
        INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
        ON CONFLICT(klucz) DO UPDATE SET wartosc = excluded.wartosc
    """, (VERSION,))
