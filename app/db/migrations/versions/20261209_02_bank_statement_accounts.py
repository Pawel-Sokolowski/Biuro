"""Remember office accounts even when their statements have no receipts."""

from app.db.bank_statement_accounts_schema import VERSION, apply

revision = VERSION
down_revision = '20261209_01'
branch_labels = None
depends_on = None


def upgrade():
    from alembic import op

    class Connection:
        def execute(self, statement, params=()):
            return op.get_bind().exec_driver_sql(statement, params)

    apply(Connection())


def downgrade():
    raise RuntimeError('Restore a backup to remove statement accounts.')
