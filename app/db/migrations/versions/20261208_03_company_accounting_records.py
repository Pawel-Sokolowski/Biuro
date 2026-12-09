"""Add premises and fixed asset depreciation records."""

from app.db.company_accounting_records_schema import VERSION, apply

revision = VERSION
down_revision = '20261208_02'
branch_labels = None
depends_on = None


def upgrade():
    from alembic import op

    class Connection:
        def execute(self, statement, params=()):
            return op.get_bind().exec_driver_sql(statement, params)

    apply(Connection())


def downgrade():
    raise RuntimeError('Restore a backup to remove the accounting registers.')
