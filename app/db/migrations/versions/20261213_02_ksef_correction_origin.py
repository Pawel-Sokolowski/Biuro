"""Preserve the KSeF correction reference between imports."""

from app.db.ksef_correction_schema import VERSION, apply

revision = VERSION
down_revision = '20261213_01'
branch_labels = None
depends_on = None


def upgrade():
    from alembic import op

    class Connection:
        def execute(self, statement, params=()):
            return op.get_bind().exec_driver_sql(statement, params)

    apply(Connection())


def downgrade():
    from alembic import op

    op.drop_index('idx_faktury_kosz_active_ksef', table_name='faktury_kosz')
    op.drop_column('faktury', 'ksef_correction_origin')
    op.execute("UPDATE app_settings SET wartosc = '20261213_01' WHERE klucz = 'schema_hash'")
