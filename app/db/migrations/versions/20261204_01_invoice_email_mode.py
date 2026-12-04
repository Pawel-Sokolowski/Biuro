"""Keep local PDF delivery separate from emails queued for KSeF acceptance."""

revision = '20261204_01'
down_revision = '20261202_01'
branch_labels = None
depends_on = None


def upgrade():
    from alembic import op
    from app.db.invoice_email_mode_schema import apply

    class Connection:
        def execute(self, statement, params=()):
            return op.get_bind().exec_driver_sql(statement, params)

    apply(Connection())


def downgrade():
    raise RuntimeError('Use a verified backup to restore the previous schema.')
