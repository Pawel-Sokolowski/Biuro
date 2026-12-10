"""Index cached mail used for company backups and Saldeo results."""

from app.db.mail_automation_schema import VERSION, apply

revision = VERSION
down_revision = '20261209_02'
branch_labels = None
depends_on = None


def upgrade():
    from alembic import op

    class Connection:
        def execute(self, statement, params=None):
            return op.get_bind().exec_driver_sql(statement if params is not None else statement.replace('%', '%%'),
                                                 params or ())

    apply(Connection())


def downgrade():
    from alembic import op

    op.execute('DROP INDEX IF EXISTS idx_email_backup_latest, idx_email_backup_reports, idx_email_saldeo_results')
    op.execute("UPDATE app_settings SET wartosc = '20261209_02' WHERE klucz = 'schema_hash'")
