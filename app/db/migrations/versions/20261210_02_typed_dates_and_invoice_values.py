"""Use native PostgreSQL types for document dates and invoice position values."""

from app.db.typed_values_schema import VERSION, apply

revision = VERSION
down_revision = '20261210_01'
branch_labels = None
depends_on = None


def upgrade():
    from alembic import op

    class Connection:
        def execute(self, statement, params=()):
            return op.get_bind().exec_driver_sql(statement, params)

    apply(Connection())


def downgrade():
    raise RuntimeError('Odtwórz zweryfikowaną kopię bazy przed konwersją, aby wrócić do poprzedniego schematu.')
