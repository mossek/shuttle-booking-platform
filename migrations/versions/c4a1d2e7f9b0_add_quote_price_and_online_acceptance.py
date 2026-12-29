"""add quote price and online acceptance

Revision ID: c4a1d2e7f9b0
Revises: f67f76157b1f
Create Date: 2026-12-29 20:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4a1d2e7f9b0"
down_revision: str | Sequence[str] | None = "f67f76157b1f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_COLUMNS = (
    "source",
    "amount",
    "full_day",
    "included_km",
    "extra_km_rate",
    "included_hours",
    "extra_hour_rate",
    "quote_note",
    "valid_until",
    "public_token",
    "quoted_at",
    "responded_at",
)


def upgrade() -> None:
    """Upgrade schema. Only adds columns, so the old version keeps working during a
    blue-green deploy and after a rollback: new NOT NULL columns have defaults."""
    with op.batch_alter_table("quote_requests") as batch_op:
        batch_op.add_column(
            sa.Column("source", sa.String(length=20), server_default="website", nullable=False)
        )
        batch_op.add_column(sa.Column("amount", sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column("full_day", sa.Boolean(), server_default=sa.text("false"), nullable=False)
        )
        batch_op.add_column(sa.Column("included_km", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("extra_km_rate", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("included_hours", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("extra_hour_rate", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("quote_note", sa.String(length=1000), nullable=True))
        batch_op.add_column(sa.Column("valid_until", sa.Date(), nullable=True))
        batch_op.add_column(sa.Column("public_token", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("quoted_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("responded_at", sa.DateTime(), nullable=True))
        batch_op.create_index(
            "ix_quote_requests_public_token", ["public_token"], unique=True
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("quote_requests") as batch_op:
        batch_op.drop_index("ix_quote_requests_public_token")
        for column in reversed(NEW_COLUMNS):
            batch_op.drop_column(column)
