"""Baseline: preserve/upgrade legacy databases and add mailbox UID generations.

Revision ID: 20261104_01
"""
revision = "20261104_01"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    from alembic import op
    from app.db.schema_baseline import apply

    # Use the same transaction for the schema changes and the Alembic revision.
    with op.get_bind().connection.driver_connection.cursor() as cur:
        apply(cur)


def downgrade():
    raise RuntimeError("The accounting baseline cannot be downgraded destructively. Restore a verified backup.")
