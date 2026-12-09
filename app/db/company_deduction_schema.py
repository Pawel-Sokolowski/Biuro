"""Store deduction percentages alongside historical monetary fields."""

VERSION = '20261209_01'


def apply(conn):
    conn.execute("""
        ALTER TABLE company_vehicles
            ADD COLUMN IF NOT EXISTS vat_percent numeric(7,4) CHECK (vat_percent BETWEEN 0 AND 100),
            ADD COLUMN IF NOT EXISTS cost_percent numeric(7,4) CHECK (cost_percent BETWEEN 0 AND 100),
            ALTER COLUMN vat_amount DROP NOT NULL,
            ALTER COLUMN deductible_cost DROP NOT NULL
    """)
    conn.execute("""
        ALTER TABLE company_depreciation
            ADD COLUMN IF NOT EXISTS deductible_percent numeric(7,4) CHECK (deductible_percent BETWEEN 0 AND 100),
            ADD COLUMN IF NOT EXISTS remaining_amount numeric(14,2) CHECK (remaining_amount >= 0),
            ALTER COLUMN initial_value DROP NOT NULL,
            ALTER COLUMN deducted_amount DROP NOT NULL
    """)
    conn.execute("""
        INSERT INTO app_settings(klucz, wartosc) VALUES ('schema_hash', %s)
        ON CONFLICT(klucz) DO UPDATE SET wartosc = EXCLUDED.wartosc
    """, (VERSION,))
