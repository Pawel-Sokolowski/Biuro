"""Record invoice SMTP attempts and durable acceptance evidence."""

revision = '20261204_02'
down_revision = '20261204_01'
branch_labels = None
depends_on = None


def upgrade():
    from alembic import op
    from app.db.invoice_email_history_schema import apply

    apply(op.get_bind())


def downgrade():
    raise RuntimeError('Use a verified backup to restore the previous schema.')
