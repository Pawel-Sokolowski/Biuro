"""Index mail notification lookups by account and message ID."""

from app.db.email_notification_index_schema import VERSION, apply

revision = VERSION
down_revision = '20261216_01'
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

    op.drop_index('idx_email_account_message_id', table_name='wiadomosci_email')
    op.execute("UPDATE app_settings SET wartosc = '20261216_01' WHERE klucz = 'schema_hash'")
