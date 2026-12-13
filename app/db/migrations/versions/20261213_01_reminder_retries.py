"""Allow retrying confirmed pre-delivery failures."""

from app.db.reminder_retry_schema import VERSION, apply

revision = VERSION
down_revision = '20261211_02'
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

    op.drop_column('email_reminder_log', 'retryable')
    op.execute("UPDATE app_settings SET wartosc = '20261211_02' WHERE klucz = 'schema_hash'")
