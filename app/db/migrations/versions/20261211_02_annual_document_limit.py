"""Remember the year settled by each generated billable activity."""

from app.db.annual_document_limit_schema import VERSION, apply

revision = VERSION
down_revision = '20261211_01'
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

    op.drop_index('uq_uslugi_rozliczenie_limitu', table_name='uslugi_dodatkowe_firma')
    op.drop_column('uslugi_dodatkowe_firma', 'rozliczenie_limitu_rok')
    op.execute("UPDATE app_settings SET wartosc = '20261211_01' WHERE klucz = 'schema_hash'")
