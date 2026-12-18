"""Store the payment date agreed with the buyer."""

from app.db.receivables_schema import VERSION, apply

revision = VERSION
down_revision = '20261215_01'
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

    op.drop_column('faktury', 'promised_payment_date')
    op.execute("UPDATE app_settings SET wartosc = '20261215_01' WHERE klucz = 'schema_hash'")
