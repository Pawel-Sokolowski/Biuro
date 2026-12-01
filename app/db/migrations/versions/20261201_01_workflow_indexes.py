"""Index dashboard reads, company notes and billable services."""

revision = '20261201_01'
down_revision = '20261127_02'
branch_labels = None
depends_on = None


def upgrade():
    from alembic import op
    from app.db.workflow_index_schema import apply

    class Connection:
        def execute(self, statement, params=()):
            return op.get_bind().exec_driver_sql(statement, params)

    apply(Connection())


def downgrade():
    raise RuntimeError('Use a verified backup to restore the previous schema.')
