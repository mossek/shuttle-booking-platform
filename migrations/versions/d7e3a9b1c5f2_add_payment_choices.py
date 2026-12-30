"""add payment choices, payment settings and quote expiry time

Revision ID: d7e3a9b1c5f2
Revises: c4a1d2e7f9b0
Create Date: 2026-12-30 18:30:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d7e3a9b1c5f2"
down_revision: str | Sequence[str] | None = "c4a1d2e7f9b0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_COLUMNS = (
    ("payment_option", sa.String(length=10)),
    ("payment_method", sa.String(length=10)),
    ("payment_link", sa.String(length=500)),
    ("paid_amount", sa.Integer()),
    ("paid_at", sa.DateTime()),
    ("expires_at", sa.DateTime()),
)


def upgrade() -> None:
    """Upgrade schema. Only adds nullable columns and a new table, so the old
    version keeps working during a blue-green deploy and after a rollback."""
    with op.batch_alter_table("quote_requests") as batch_op:
        for name, kind in NEW_COLUMNS:
            batch_op.add_column(sa.Column(name, kind, nullable=True))
    op.create_table(
        "payment_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("account_holder", sa.String(length=100), nullable=False),
        sa.Column("bank_name", sa.String(length=50), nullable=False),
        sa.Column("account_number", sa.String(length=30), nullable=False),
        sa.Column("branch_code", sa.String(length=10), nullable=True),
        sa.Column("deposit_percent", sa.Integer(), nullable=False),
        sa.Column("offer_links", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("payment_settings")
    with op.batch_alter_table("quote_requests") as batch_op:
        for name, _ in reversed(NEW_COLUMNS):
            batch_op.drop_column(name)
