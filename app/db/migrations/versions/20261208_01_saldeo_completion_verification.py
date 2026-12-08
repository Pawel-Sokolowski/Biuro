"""Store Saldeo completion verification basis and the period actually checked."""

revision = '20261208_01'
down_revision = '20261204_02'
branch_labels = None
depends_on = None


def upgrade():
    from alembic import op

    connection = op.get_bind()
    connection.exec_driver_sql(
        "ALTER TABLE saldeo_web_events ADD COLUMN IF NOT EXISTS completion_basis "
        "TEXT NOT NULL DEFAULT 'legacy'")
    connection.exec_driver_sql(
        "ALTER TABLE saldeo_web_events ADD COLUMN IF NOT EXISTS source_period TEXT")


def downgrade():
    raise RuntimeError('Restore a verified backup rather than discard Saldeo verification history.')
