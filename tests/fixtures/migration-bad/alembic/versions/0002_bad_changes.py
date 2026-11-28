"""Bad migration: locking index, unsafe NOT NULL, destructive drop/alter, no timeouts, empty downgrade."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_bad_changes"
down_revision = "0001_init"


def upgrade() -> None:
    op.create_index("ix_orders_status", "orders", ["status"])
    op.add_column("orders", sa.Column("currency", sa.String(length=3), nullable=False))
    op.drop_column("orders", "legacy_code")
    op.alter_column("orders", "amount", type_=sa.BigInteger())


def downgrade() -> None:
    pass
