"""Keep trashed invoice allocations and import KSeF payment evidence."""

from app.db.invoice_recovery_schema import VERSION, apply

revision = VERSION
down_revision = '20261213_02'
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

    op.execute('DELETE FROM faktury_uslugi_dodatkowe WHERE trash_id IS NOT NULL')
    op.drop_index('idx_faktury_uslugi_dodatkowe_trash', table_name='faktury_uslugi_dodatkowe')
    op.drop_constraint('faktury_uslugi_dodatkowe_owner_check', 'faktury_uslugi_dodatkowe')
    op.drop_column('faktury_uslugi_dodatkowe', 'trash_id')
    op.alter_column('faktury_uslugi_dodatkowe', 'invoice_id', nullable=False)
    op.drop_column('faktury', 'ksef_paid_in_full')
    op.execute("UPDATE app_settings SET wartosc = '20261213_02' WHERE klucz = 'schema_hash'")
