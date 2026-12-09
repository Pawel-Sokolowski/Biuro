"""Add deductible percentages to company registers."""

from app.db.company_deduction_schema import VERSION, apply

revision = VERSION
down_revision = '20261208_03'
branch_labels = None
depends_on = None


def upgrade():
    from alembic import op

    class Connection:
        def execute(self, statement, params=()):
            return op.get_bind().exec_driver_sql(statement, params)

    apply(Connection())


def downgrade():
    raise RuntimeError('Restore a backup to remove deduction percentages.')
