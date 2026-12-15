"""Allow individual companies to opt out of document reminders."""

from app.db.company_document_reminder_schema import VERSION, apply

revision = VERSION
down_revision = '20261214_01'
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

    op.drop_column('firmy', 'bez_przypomnien_o_dokumentach')
    op.execute("UPDATE app_settings SET wartosc = '20261214_01' WHERE klucz = 'schema_hash'")
