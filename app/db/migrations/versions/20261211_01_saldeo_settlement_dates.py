"""Store the date of the first Saldeo settlement observation."""

from app.db.saldeo_settlements_schema import VERSION, apply

revision = VERSION
down_revision = '20261210_02'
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

    op.drop_column('statusy_miesieczne', 'saldeo_kadry_wykryto')
    op.drop_column('statusy_miesieczne', 'saldeo_ksiegowosc_wykryto')
    op.execute("UPDATE app_settings SET wartosc = '20261210_02' WHERE klucz = 'schema_hash'")
