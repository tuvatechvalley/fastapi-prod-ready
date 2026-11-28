"""Concurrent index without autocommit_block()."""

from __future__ import annotations

from alembic import op

revision = "0003_no_autocommit"
down_revision = "0002_bad_changes"


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    op.execute("SET statement_timeout = '30s'")
    op.create_index("ix_payments_order_id", "payments", ["order_id"], postgresql_concurrently=True)


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    op.execute("SET statement_timeout = '30s'")
    op.drop_index("ix_payments_order_id", table_name="payments", postgresql_concurrently=True)
