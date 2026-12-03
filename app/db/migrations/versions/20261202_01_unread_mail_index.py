"""Add the partial index used by unread-mail counts."""

revision = '20261202_01'
down_revision = '20261201_01'
branch_labels = None
depends_on = None


def upgrade():
    from alembic import op
    from app.db.unread_mail_index_schema import apply

    class Connection:
        def execute(self, statement, params=()):
            return op.get_bind().exec_driver_sql(statement, params)

    apply(Connection())


def downgrade():
    raise RuntimeError('Use a verified backup to restore the previous schema.')
